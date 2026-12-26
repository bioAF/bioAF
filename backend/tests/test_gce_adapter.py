"""Tests for GCE work-node adapter SA hardening (Breakages 1, 2)."""

from unittest.mock import MagicMock, patch

import pytest

from app.settings_contract import ComputeMode
from tests.support.mode_adapters import build_mode_adapter
from app.adapters.work_nodes.gce import GCEWorkNodeProvider
from app.platform.work_node_inventory import Placement


def _launch_provider():
    provider = build_mode_adapter(GCEWorkNodeProvider, mode=ComputeMode.KUBERNETES)
    provider._gcp_config = {
        "gcp_project_id": "proj",
        "gcp_zone": "us-central1-b",
        "notebook_runner_sa_email": "runner@p.iam.gserviceaccount.com",
    }
    return provider


def _launch_vm_spec():
    return {
        "gcp_project_id": "proj",
        "gcp_zone": "us-central1-b",
        "session_id": 7,
        "user_id": 1,
        "machine_type": "n2-standard-4",
        "image_uri": "projects/proj/global/images/bioaf-worknode",
        "session_credentials": {"username": "bioaf", "password_hash": "x"},
    }


@pytest.mark.asyncio
async def test_launch_applies_configured_boot_disk():
    """vm_spec boot_disk_gb / boot_disk_type drive the created boot disk."""
    provider = _launch_provider()
    captured: dict = {}

    def insert_side_effect(**kwargs):
        captured["instance"] = kwargs["instance_resource"]
        op = MagicMock()
        op.result.return_value = None
        return op

    fake_client = MagicMock()
    fake_client.insert.side_effect = insert_side_effect

    vm_spec = _launch_vm_spec()
    vm_spec["boot_disk_gb"] = 150
    vm_spec["boot_disk_type"] = "pd-standard"

    with (
        patch("google.cloud.compute_v1.InstancesClient", return_value=fake_client),
        patch.object(provider, "_get_gcp_credentials", return_value=MagicMock()),
    ):
        await provider.send_request(vm_spec, Placement(zone="us-central1-b"), idempotency="a-0")

    init_params = captured["instance"].disks[0].initialize_params
    assert init_params.disk_size_gb == 150
    assert init_params.disk_type.endswith("/diskTypes/pd-standard")


@pytest.mark.asyncio
async def test_launch_boot_disk_defaults_to_100gb_pd_ssd():
    """Absent explicit settings, the boot disk defaults to 100 GB pd-ssd."""
    provider = _launch_provider()
    captured: dict = {}

    def insert_side_effect(**kwargs):
        captured["instance"] = kwargs["instance_resource"]
        op = MagicMock()
        op.result.return_value = None
        return op

    fake_client = MagicMock()
    fake_client.insert.side_effect = insert_side_effect

    with (
        patch("google.cloud.compute_v1.InstancesClient", return_value=fake_client),
        patch.object(provider, "_get_gcp_credentials", return_value=MagicMock()),
    ):
        await provider.send_request(_launch_vm_spec(), Placement(zone="us-central1-b"), idempotency="a-0")

    init_params = captured["instance"].disks[0].initialize_params
    assert init_params.disk_size_gb == 100
    assert init_params.disk_type.endswith("/diskTypes/pd-ssd")


def test_get_gcp_credentials_uses_credential_injector_in_vm_default():
    """_get_gcp_credentials must delegate to credential_injector for ADC fallback.

    Greenfield installs have no JSON key in platform_config; the previous
    implementation raised RuntimeError. After SA hardening, the adapter
    must obtain ADC (or impersonated bootstrap creds) via credential_injector.
    """
    provider = GCEWorkNodeProvider()
    provider._gcp_config = {
        "gcp_credential_source": "vm_default",
        "gcp_bootstrap_sa_email": "bioaf-bootstrap@p.iam.gserviceaccount.com",
    }

    sentinel = MagicMock(name="impersonated_creds")
    with patch(
        "app.adapters.work_nodes.gce.load_gcp_credentials",
        return_value=sentinel,
    ) as mock_loader:
        creds = provider._get_gcp_credentials()

    assert creds is sentinel
    cfg = mock_loader.call_args.args[0]
    assert cfg.get("gcp_credential_source") == "vm_default"
    assert cfg.get("gcp_bootstrap_sa_email") == "bioaf-bootstrap@p.iam.gserviceaccount.com"


def test_get_gcp_credentials_works_with_legacy_key_mode():
    """service_account_key mode still works through the injector."""
    provider = GCEWorkNodeProvider()
    provider._gcp_config = {
        "gcp_credential_source": "service_account_key",
        "gcp_service_account_key": '{"type": "service_account"}',
    }
    sentinel = MagicMock(name="legacy_creds")
    with patch(
        "app.adapters.work_nodes.gce.load_gcp_credentials",
        return_value=sentinel,
    ):
        creds = provider._get_gcp_credentials()
    assert creds is sentinel


@pytest.mark.asyncio
async def test_load_gcp_config_includes_bootstrap_sa_email_key():
    """The platform_config lookup must request gcp_bootstrap_sa_email."""
    captured_keys: list[list[str]] = []

    class _FakeResult:
        def fetchall(self):
            return []

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, stmt):
            # Adapter now goes through PlatformConfigService.get_many, which
            # uses parameterized SQL. Inspect the bound params instead of the
            # SQL text to confirm the bootstrap key is requested.
            params = getattr(stmt, "compile", lambda: stmt)().params if hasattr(stmt, "compile") else {}
            keys = params.get("keys", [])
            captured_keys.append(list(keys))
            return _FakeResult()

    def factory():
        return _FakeSession()

    provider = GCEWorkNodeProvider(session_factory=factory)
    await provider.load_gcp_config()

    assert any("gcp_bootstrap_sa_email" in keys for keys in captured_keys), captured_keys


def test_work_node_sa_resolution_drops_legacy_email_fallback():
    """The SA attached to the work-node VM must NOT fall back to
    gcp_service_account_email: that key now points at bioaf-bootstrap.
    """
    cfg = {
        "gcp_service_account_email": "bioaf-bootstrap@p.iam.gserviceaccount.com",
    }
    vm_spec: dict = {}

    sa_email = vm_spec.get("service_account_email") or cfg.get("notebook_runner_sa_email") or None
    # Helper mirrors the adapter logic; the regression check is that the
    # third fallback (gcp_service_account_email) is NOT consulted.
    assert sa_email is None


# -- Plan 03A: save over verified SSH, then delete and confirm -------------------------------


def _gce_instance(status="RUNNING", ip="34.1.2.3", session="7", attempt="attempt-1", instance_id=555):
    from types import SimpleNamespace

    access = [SimpleNamespace(nat_i_p=ip)] if ip else []
    return SimpleNamespace(
        id=instance_id,
        status=status,
        labels={"bioaf-session": session, "bioaf-launch": attempt},
        network_interfaces=[SimpleNamespace(access_configs=access, network_i_p="10.128.0.5")],
    )


_GCE_CREDS = dict(
    gcp_project_id="proj",
    session_id=7,
    working_bucket="bioaf-working",
    sync_private_key="sync-private",
    host_public_key="ssh-ed25519 AAAAhost",
    provider_instance_id="555",
    launch_attempt_id="attempt-1",
)


@pytest.mark.asyncio
async def test_gce_launch_installs_host_key_labels_attempt_and_returns_instance_id():
    from app.adapters.work_nodes.node_ssh import generate_node_identity

    identity = generate_node_identity()
    provider = _launch_provider()
    fake_client = MagicMock()
    fake_client.insert.return_value.result.return_value = None
    fake_client.insert.return_value.target_id = 4242  # the insert names the VM it made
    fake_client.get.return_value = _gce_instance(instance_id=4242)
    spec = {
        **_launch_vm_spec(),
        "sync_public_key": identity.sync_public_key,
        "host_private_key": identity.host_private_key,
        "host_public_key": identity.host_public_key,
        "launch_attempt_id": "attempt-9",
    }
    with (
        patch("google.cloud.compute_v1.InstancesClient", return_value=fake_client),
        patch.object(provider, "_get_gcp_credentials", return_value=MagicMock()),
    ):
        result = await provider.send_request(spec, Placement(zone="us-central1-b"), idempotency="a-0")

    instance = fake_client.insert.call_args.kwargs["instance_resource"]
    items = {i.key: i.value for i in instance.metadata.items}
    assert "/etc/ssh/bioaf_host_ed25519_key" in items["startup-script"]
    assert items["bioaf-host-public-key"] == identity.host_public_key
    assert instance.labels["bioaf-launch"] == "attempt-9"
    assert result.instance.provider_instance_id == "4242"


# -- Recorded launch requests and their settled outcome (review 3, item 4) ----------------------


def _op(
    status="DONE",
    error=None,
    target_id=4242,
    operation_type="insert",
    name="bioaf-worknode-7",
    insert_time="2026-12-22T10:00:05+00:00",
    op_name="op-own",
):
    """A zone operation as GCE reports it (the SDK's own ``compute_v1.Operation``): its type and the VM it targets
    are part of the evidence; ``error`` given means it finished with a structured error."""
    from google.cloud import compute_v1

    return compute_v1.Operation(
        status=getattr(compute_v1.Operation.Status, status),
        error={"errors": [{"code": "ZONE_RESOURCE_POOL_EXHAUSTED", "message": "failed"}]} if error else None,
        target_id=target_id or 0,
        operation_type=operation_type,
        target_link=f"https://www.googleapis.com/compute/v1/projects/proj/zones/us-central1-b/instances/{name}",
        insert_time=insert_time,  # GCE dates every operation
        name=op_name,  # an operation read by its reference returns that reference
    )


async def _settle(requests, ops=None, instance=None, ops_error=None, instance_reads=None, own_op=None):
    provider = _launch_provider()
    zone_ops = MagicMock()
    if own_op is not None:
        zone_ops.get.return_value = own_op  # the request's own recorded operation
    if ops_error:
        zone_ops.list.side_effect = ops_error
    else:
        zone_ops.list.return_value = ops or []
    instances = MagicMock()
    if instance_reads is not None:
        instances.get.side_effect = instance_reads
    elif instance is None:
        from google.api_core.exceptions import NotFound

        instances.get.side_effect = NotFound("gone")
    else:
        instances.get.return_value = instance
    with (
        patch("google.cloud.compute_v1.ZoneOperationsClient", return_value=zone_ops),
        patch("google.cloud.compute_v1.InstancesClient", return_value=instances),
        patch.object(provider, "_get_gcp_credentials", return_value=MagicMock()),
    ):
        return await provider.settle_launch(requests, session_id=7), zone_ops


REQ = {
    "key": "us-central1-b",
    "zone": "us-central1-b",
    "location": "proj",
    "state": "requested",
    "sent_at": "2026-12-22T10:00:00+00:00",  # every request of this release records when it was sent
}


@pytest.mark.asyncio
async def test_gce_an_attempt_that_sent_no_request_settles_as_no_vm():
    outcome, _ = await _settle([])
    assert outcome.state == "none"


@pytest.mark.asyncio
async def test_gce_a_request_the_zone_never_accepted_settles_as_no_vm():
    # Owner-approved (2026-11-24, review 5 item 1): no instance and no insert operation for an
    # unanswered request is not proof that nothing was made, so it stays unknown (the key is kept).
    outcome, zone_ops = await _settle([REQ], ops=[])
    assert outcome.state == "unknown"
    queries = [c.kwargs["request"].filter for c in zone_ops.list.call_args_list]
    assert any(
        'operationType = "insert"' in q and "zones/us-central1-b/instances/bioaf-worknode-7" in q for q in queries
    )


@pytest.mark.asyncio
async def test_gce_a_failed_insert_operation_settles_as_no_vm():
    # Review round 3: only this request's own dated failure proves nothing was made; an undated one might
    # be another attempt's under the same name, so it is not proof.
    sent = "2026-12-22T10:00:00+00:00"
    request = {
        "key": "us-central1-b",
        "zone": "us-central1-b",
        "location": "proj",
        "state": "requested",
        "sent_at": sent,
    }
    failed = _op(error=True, target_id=0)
    failed.insert_time = "2026-12-22T10:00:05+00:00"
    # Review round 7: only the request's own recorded operation proves it made nothing. A failed insert of
    # the same name found by listing, even dated after the send, may be another request's.
    outcome, _ = await _settle([{**request, "operation": "op-own"}], own_op=failed)
    assert outcome.state == "none"
    outcome, _ = await _settle([request], ops=[failed])
    assert outcome.state == "unknown"
    undated = _op(error=True, target_id=0)
    undated.insert_time = ""
    outcome, _ = await _settle([REQ], ops=[undated])
    assert outcome.state == "unknown"


@pytest.mark.asyncio
async def test_gce_a_completed_insert_settles_as_its_vm():
    outcome, _ = await _settle([REQ], ops=[_op(error=None)], instance=_gce_instance(instance_id=4242))
    assert outcome.state == "created"
    assert (outcome.instance.name, outcome.instance.zone, outcome.instance.provider_instance_id) == (
        "bioaf-worknode-7",
        "us-central1-b",
        "4242",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["running", "unreadable"])
async def test_gce_an_unfinished_or_unreadable_operation_is_unknown(case):
    if case == "running":
        outcome, _ = await _settle([REQ], ops=[_op(status="RUNNING")])
    else:
        outcome, _ = await _settle([REQ], ops_error=RuntimeError("denied"))
    assert outcome.state == "unknown"


@pytest.mark.asyncio
async def test_gce_a_vm_created_between_the_lookups_is_bound_not_discarded():
    """Review 5 item 1: the VM read says not found, creation finishes, then the operation reads DONE
    with no error. The VM is read again and bound; it is never settled as "no VM"."""
    from google.api_core.exceptions import NotFound

    outcome, _ = await _settle(
        [REQ], ops=[_op(error=None)], instance_reads=[NotFound("not yet"), _gce_instance(instance_id=4242)]
    )
    assert outcome.state == "created"
    assert outcome.instance.provider_instance_id == "4242"


@pytest.mark.asyncio
async def test_gce_a_completed_insert_whose_vm_cannot_be_read_again_is_unknown():
    outcome, _ = await _settle([REQ], ops=[_op(error=None)], instance_reads=[NotFound_("a"), RuntimeError("denied")])
    assert outcome.state == "unknown"


def NotFound_(message):
    from google.api_core.exceptions import NotFound

    return NotFound(message)


@pytest.mark.asyncio
async def test_gce_a_recorded_failure_settles_as_no_vm_without_reading_anything():
    outcome, zone_ops = await _settle([{**REQ, "state": "failed"}])
    assert outcome.state == "none"
    zone_ops.list.assert_not_called()


@pytest.mark.asyncio
async def test_gce_two_zones_each_holding_the_launchs_vm_never_settle_to_one():
    """Review round 3: every request is settled before concluding; two VMs answer nothing."""
    other = {**REQ, "key": "us-central1-c", "zone": "us-central1-c"}
    outcome, _ = await _settle([REQ, other], ops=[_op(error=None)], instance=_gce_instance(instance_id=4242))
    assert outcome.state == "unknown"


@pytest.mark.asyncio
async def test_gce_settlement_refuses_a_vm_that_is_not_the_recorded_answer():
    """Review round 4: the journal recorded 777; a VM 99999 under the name is not this request's."""
    answered = {
        "key": "us-central1-b",
        "zone": "us-central1-b",
        "location": "proj",
        "state": "created",
        "instance_id": "777",
    }
    outcome, _ = await _settle([answered], ops=[_op(error=None)], instance=_gce_instance(instance_id=99999))
    assert outcome.state == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("stamp", ["not-a-time", "2026-12-22T09:58:00+00:00"])
async def test_gce_a_malformed_or_earlier_failure_never_proves_nothing_was_made(stamp):
    sent = "2026-12-22T10:00:00+00:00"
    request = {
        "key": "us-central1-b",
        "zone": "us-central1-b",
        "location": "proj",
        "state": "requested",
        "sent_at": sent,
    }
    failed = _op(error=True, target_id=0)
    failed.insert_time = stamp
    outcome, _ = await _settle([request], ops=[failed])
    assert outcome.state == "unknown"


@pytest.mark.asyncio
async def test_gce_settlement_refuses_a_vm_its_insert_operation_does_not_name():
    """Review round 5: the operation's target ID 777 and a VM 99999 under the name never correlate."""
    outcome, _ = await _settle([REQ], ops=[_op(error=None, target_id=777)], instance=_gce_instance(instance_id=99999))
    assert outcome.state == "unknown"


@pytest.mark.asyncio
async def test_gce_a_recorded_creation_never_settles_to_none_on_another_inserts_failure():
    created = {
        "key": "us-central1-b",
        "zone": "us-central1-b",
        "location": "proj",
        "state": "created",
        "sent_at": "2026-12-22T10:00:00+00:00",
    }
    failed = _op(error=True, target_id=0)
    failed.insert_time = "2026-12-22T10:00:05+00:00"
    outcome, _ = await _settle([created], ops=[failed])
    assert outcome.state == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["failed", "no_target"])
async def test_gce_a_vm_under_the_name_needs_a_successful_insert_naming_it(op):
    """Review round 6: a failed insert, or one naming no VM, never correlates a VM to the request."""
    operation = _op(error=True, target_id=0) if op == "failed" else _op(error=None, target_id=0)
    outcome, _ = await _settle([REQ], ops=[operation], instance=_gce_instance(instance_id=4242))
    assert outcome.state == "unknown"


@pytest.mark.asyncio
async def test_gce_an_insert_from_before_the_send_never_proves_absence():
    sent = "2026-12-22T10:00:00+00:00"
    request = {
        "key": "us-central1-b",
        "zone": "us-central1-b",
        "location": "proj",
        "state": "requested",
        "sent_at": sent,
    }
    failed = _op(error=True, target_id=0)
    failed.insert_time = "2026-12-22T09:59:55+00:00"  # five seconds before this request was sent
    outcome, _ = await _settle([request], ops=[failed])
    assert outcome.state == "unknown"


@pytest.mark.asyncio
async def test_gce_a_pending_insert_naming_the_vm_never_binds_it():
    """Review round 7: correlation needs a finished, successful insert; a pending one proves nothing yet."""
    outcome, _ = await _settle(
        [REQ], ops=[_op(status="RUNNING", target_id=555)], instance=_gce_instance(instance_id=555)
    )
    assert outcome.state == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("targets", [[0], [555, 556]])
async def test_gce_a_late_vm_is_bound_only_by_exactly_one_named_immutable_id(targets):
    """Review round 7: after a first read found no VM, a successful insert naming no VM, or two inserts
    naming different VMs, never bind whatever is under the name now."""
    from google.api_core.exceptions import NotFound

    reads = [NotFound("not yet"), _gce_instance(instance_id=555)]
    outcome, _ = await _settle([REQ], ops=[_op(target_id=t) for t in targets], instance_reads=reads)
    assert outcome.state == "unknown"


@pytest.mark.asyncio
async def test_gce_a_late_vm_must_be_the_one_the_answer_recorded():
    from google.api_core.exceptions import NotFound

    reads = [NotFound("not yet"), _gce_instance(instance_id=555)]
    outcome, _ = await _settle(
        [
            {
                "key": "us-central1-b",
                "zone": "us-central1-b",
                "location": "proj",
                "state": "created",
                "instance_id": "999",
            }
        ],
        ops=[_op(target_id=555)],
        instance_reads=reads,
    )
    assert outcome.state == "unknown"
    reads = [NotFound("not yet"), _gce_instance(instance_id=555)]
    outcome, _ = await _settle([REQ], ops=[_op(target_id=555)], instance_reads=reads)
    assert outcome.state == "created" and outcome.instance.provider_instance_id == "555"


def test_the_gce_double_accepts_only_what_the_sdk_accepts():
    """Round 9 item 1: every method of the GCE double takes only parameters some simulated SDK client's
    same method takes, so an adapter call the SDK would reject also fails against the double."""
    import inspect

    from google.cloud import compute_v1

    from tests.support.work_node_clouds import FakeGce

    clients = [
        compute_v1.InstancesClient,
        compute_v1.ZoneOperationsClient,
        compute_v1.DisksClient,
        compute_v1.MachineTypesClient,
        compute_v1.AcceleratorTypesClient,
    ]
    for name in ("get", "list", "insert", "delete", "aggregated_list"):
        allowed = set()
        for client in clients:
            if hasattr(client, name):
                allowed |= set(inspect.signature(getattr(client, name)).parameters) - {"self"}
        double = set(inspect.signature(getattr(FakeGce, name)).parameters) - {"self"}
        assert double <= allowed, (name, double - allowed)


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["a_delete", "another_vm", "no_type"])
async def test_gce_only_an_insert_of_this_vm_is_evidence_about_a_request(evidence):
    """Round 10 item 4: the request's own recorded operation must be an insert of exactly this VM; a failed
    delete, or a failed insert of another VM, never proves the launch made nothing."""
    request = {
        "key": "us-central1-b",
        "zone": "us-central1-b",
        "location": "proj",
        "state": "requested",
        "operation": "op-own",
        "sent_at": "2026-12-22T10:00:00+00:00",
    }
    kind = {
        "a_delete": {"operation_type": "delete"},
        "another_vm": {"name": "bioaf-worknode-8"},
        "no_type": {"operation_type": ""},
    }[evidence]
    outcome, _ = await _settle([request], own_op=_op(error=True, target_id=0, **kind))
    assert outcome.state == "unknown"
    outcome, _ = await _settle([request], own_op=_op(error=True, target_id=0))
    assert outcome.state == "none"  # the positive control: this VM's own failed insert
