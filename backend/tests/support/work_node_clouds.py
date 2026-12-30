"""Cloud boundary doubles for the Work Node adapters (EC2 and GCE).

The real adapters run against these in place of boto3's EC2 client and google-cloud-compute's
clients, so a test exercises the adapter's own request building, journalling, settlement and
deletion. The doubles model what makes Work Nodes hard: a request can be refused, lost after the
provider acted, or still running; listings lag creation; pages can fail; a name can be reused.

Every call is recorded in ``calls`` as ``(operation, kwargs)``.
"""

from __future__ import annotations

import builtins

import itertools
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Any, Callable


# -- EC2 ----------------------------------------------------------------------------------------


def client_error(code: str, status: int, operation: str = "RunInstances"):
    from botocore.exceptions import ClientError

    return ClientError(
        {"Error": {"Code": code, "Message": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, operation
    )


@dataclass
class FakeEc2:
    """An EC2 client double: RunInstances, DescribeInstances (with lag), TerminateInstances,
    DescribeImages and DescribeInstanceTypeOfferings.

    ``run_behaviors`` is consumed one entry per RunInstances call: ``"create"`` (default), a
    ``ClientError`` to raise with no instance made, or ``("lost", exc)`` to make the instance and
    then raise ``exc`` as if the reply was lost.

    ``hidden`` holds instance ids DescribeInstances does not list yet (eventual consistency);
    ``describe_failures`` is a count of DescribeInstances calls that raise before succeeding.
    """

    subnets: dict[str, str] = field(default_factory=lambda: {"subnet-a": "us-west-1a", "subnet-b": "us-west-1c"})
    account: str = "111122223333"
    images: list[dict] = field(default_factory=list)
    run_behaviors: list[Any] = field(default_factory=list)
    hidden: set[str] = field(default_factory=set)
    describe_failures: int = 0
    offerings: dict[str, set[str]] | None = None
    instances: dict[str, dict] = field(default_factory=dict)
    calls: list[tuple[str, dict]] = field(default_factory=list)
    _ids: Any = field(default_factory=lambda: itertools.count(1))
    terminate_error: Exception | None = None
    # Termination is reported in this many DescribeInstances reads after TerminateInstances.
    terminate_after_reads: int = 0
    owner_id: str = "111122223333"

    def run_instances(self, **kwargs):
        self.calls.append(("run_instances", kwargs))
        behavior = self.run_behaviors.pop(0) if self.run_behaviors else "create"
        if isinstance(behavior, Exception):
            raise behavior
        token = kwargs.get("ClientToken")
        subnet = kwargs["NetworkInterfaces"][0]["SubnetId"]
        for inst in self.instances.values():
            if token and inst["_token"] == token and inst["_subnet"] == subnet:
                return {"Instances": [self._public(inst)], "OwnerId": self.owner_id}
        inst = self._make(kwargs, token, subnet)
        if isinstance(behavior, tuple) and behavior[0] == "lost":
            raise behavior[1]
        return {"Instances": [self._public(inst)], "OwnerId": self.owner_id}

    def _make(self, kwargs: dict, token: str | None, subnet: str) -> dict:
        iid = f"i-{next(self._ids):017x}"
        tags = []
        for spec in kwargs.get("TagSpecifications", []):
            if spec["ResourceType"] == "instance":
                tags = list(spec["Tags"])
        inst = {
            "InstanceId": iid,
            "InstanceType": kwargs.get("InstanceType"),
            "ImageId": kwargs.get("ImageId"),
            "State": {"Name": "pending"},
            "Placement": {"AvailabilityZone": self.subnets.get(subnet, "")},
            "SubnetId": subnet,
            "VpcId": "vpc-1",
            # As EC2 reports them: the request's groups and its instance profile's ARN.
            "SecurityGroups": [
                {"GroupId": g} for ni in kwargs.get("NetworkInterfaces") or [] for g in ni.get("Groups") or []
            ],
            **(
                {
                    "IamInstanceProfile": {
                        "Arn": f"arn:aws:iam::{self.account}:instance-profile/{kwargs['IamInstanceProfile']['Name']}"
                    }
                }
                if kwargs.get("IamInstanceProfile")
                else {}
            ),
            "Tags": tags,
            "ClientToken": token or "",
            "PublicIpAddress": None,
            "PrivateIpAddress": f"10.0.0.{len(self.instances) + 10}",
            "_token": token,
            "_subnet": subnet,
            "_user_data": kwargs.get("UserData"),
            "_terminate_reads": None,
        }
        self.instances[iid] = inst
        return inst

    @staticmethod
    def _public(inst: dict) -> dict:
        return {k: v for k, v in inst.items() if not k.startswith("_")}

    def boot(self, instance_id: str, ip: str = "34.0.0.9") -> None:
        """Move an instance to running with a public address."""
        inst = self.instances[instance_id]
        inst["State"] = {"Name": "running"}
        inst["PublicIpAddress"] = ip

    def describe_instances(self, InstanceIds=None, Filters=None, **kwargs):
        self.calls.append(("describe_instances", {"InstanceIds": InstanceIds, "Filters": Filters}))
        if self.describe_failures:
            self.describe_failures -= 1
            raise client_error("RequestLimitExceeded", 503, "DescribeInstances")
        found = []
        for inst in self.instances.values():
            self._advance_termination(inst)
            if inst["InstanceId"] in self.hidden:
                continue
            if InstanceIds and inst["InstanceId"] not in InstanceIds:
                continue
            if Filters and not all(self._matches(inst, f) for f in Filters):
                continue
            found.append(self._public(inst))
        if InstanceIds and not found:
            raise client_error("InvalidInstanceID.NotFound", 400, "DescribeInstances")
        return {"Reservations": [{"OwnerId": self.account, "Instances": [i]} for i in found]}

    @staticmethod
    def _matches(inst: dict, flt: dict) -> bool:
        name, values = flt["Name"], flt["Values"]
        tags = {t["Key"]: t["Value"] for t in inst["Tags"]}
        if name.startswith("tag:"):
            return tags.get(name[4:]) in values
        if name == "client-token":
            return inst["ClientToken"] in values
        if name == "instance-state-name":
            return inst["State"]["Name"] in values
        return True

    def _advance_termination(self, inst: dict) -> None:
        reads = inst["_terminate_reads"]
        if reads is None:
            return
        if reads <= 0:
            inst["State"] = {"Name": "terminated"}
            # As EC2 reports a terminated instance (seen live): its network interfaces are gone, so it no longer
            # names a subnet, VPC, security groups, instance profile or addresses. Its ID, tags, zone, type and
            # image remain.
            for key in ("SubnetId", "VpcId", "IamInstanceProfile", "PublicIpAddress", "PrivateIpAddress"):
                inst.pop(key, None)
            inst["SecurityGroups"] = []
        else:
            inst["_terminate_reads"] = reads - 1

    def terminate_instances(self, InstanceIds):
        self.calls.append(("terminate_instances", {"InstanceIds": InstanceIds}))
        if self.terminate_error:
            raise self.terminate_error
        for iid in InstanceIds:
            inst = self.instances.get(iid)
            if inst:
                inst["State"] = {"Name": "shutting-down"}
                inst["_terminate_reads"] = self.terminate_after_reads
        return {}

    def describe_images(self, Owners=None, Filters=None, ImageIds=None, **kwargs):
        self.calls.append(("describe_images", {"Owners": Owners, "Filters": Filters, "ImageIds": ImageIds}))
        images = list(self.images)
        if ImageIds:
            images = [i for i in images if i["ImageId"] in ImageIds]
        for flt in Filters or []:
            if flt["Name"] == "name":
                images = [i for i in images if i.get("Name") in flt["Values"]]
            elif flt["Name"] == "state":
                images = [i for i in images if i.get("State", "available") in flt["Values"]]
        # Every AMI states its architecture (the catalog's are x86-64).
        return {"Images": [{"Architecture": "x86_64", **i} for i in images]}

    def describe_instance_types(self, InstanceTypes=None, **kwargs):
        """Every type is x86-64 and boots either way (what the catalog's types are on EC2)."""
        self.calls.append(("describe_instance_types", {"InstanceTypes": InstanceTypes}))
        return {
            "InstanceTypes": [
                {
                    "InstanceType": t,
                    "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]},
                    "SupportedBootModes": ["legacy-bios", "uefi"],
                }
                for t in InstanceTypes or []
            ]
        }

    def describe_instance_type_offerings(self, LocationType=None, Filters=None, **kwargs):
        self.calls.append(("describe_instance_type_offerings", {"LocationType": LocationType, "Filters": Filters}))
        types = next((f["Values"] for f in Filters or [] if f["Name"] == "instance-type"), [])
        rows = []
        for zone in set(self.subnets.values()):
            for t in types:
                if self.offerings is None or zone in self.offerings.get(t, set()):
                    rows.append({"InstanceType": t, "LocationType": "availability-zone", "Location": zone})
        return {"InstanceTypeOfferings": rows}

    def get_paginator(self, name: str):
        fake = self

        class _Paginator:
            def paginate(self, **kwargs):
                return iter([getattr(fake, name)(**kwargs)])

        return _Paginator()

    def requests(self) -> list[dict]:
        return [kw for op, kw in self.calls if op == "run_instances"]


# -- GCE ----------------------------------------------------------------------------------------


class FakeGceOperation:
    """A zonal insert operation: ``result()`` waits for it, ``done()`` and the error fields read it."""

    def __init__(self, gce: "FakeGce", zone: str, name: str, outcome: str):
        self._gce, self.zone, self.name, self.outcome = gce, zone, name, outcome
        # As the SDK's ExtendedOperation reports a failure: ``error_code`` is the numeric HTTP status and
        # ``error_message`` its text; GCE's own reason is only in the structured ``error.errors[].code``.
        self.error_code = {"stockout": 503, "quota": 403}.get(outcome)
        self.error_message = {"stockout": "does not have enough resources", "quota": "Quota exceeded"}.get(outcome)
        code = {"stockout": "ZONE_RESOURCE_POOL_EXHAUSTED", "quota": "QUOTA_EXCEEDED"}.get(outcome)
        self.error = _OpError(code) if code else None
        self.name = f"operation-{zone}-{name}"

    def _row(self) -> dict | None:
        for op in reversed(self._gce.operations):
            if op["zone"] == self.zone and (op.get("op_name") or f"operation-{op['zone']}-{op['name']}") == self.name:
                return op
        return None

    @property
    def status(self):
        """As the SDK's ExtendedOperation reports it: the operation's own status (``DONE`` once finished)."""
        row = self._row()
        return (row or {}).get("status") or ("RUNNING" if self.outcome == "running" else "DONE")

    @property
    def target_id(self):
        """As the SDK's ExtendedOperation reports it: the immutable ID of the VM the insert made (0 before)."""
        for op in reversed(self._gce.operations):
            if op["zone"] == self.zone and (op.get("op_name") or f"operation-{op['zone']}-{op['name']}") == self.name:
                return op.get("target_id") or 0
        return 0

    def done(self) -> bool:
        return self.outcome != "running"

    def result(self, timeout=None):
        from google.api_core.exceptions import DeadlineExceeded

        if self.outcome == "stockout":
            raise Exception("operation failed: ZONE_RESOURCE_POOL_EXHAUSTED: does not have enough resources")
        if self.outcome == "quota":
            raise Exception("operation failed: QUOTA_EXCEEDED")
        if self.outcome == "running":
            raise DeadlineExceeded("operation still running")
        return None


@dataclass
class FakeGce:
    """The compute_v1 Instances and ZoneOperations clients in one double.

    ``zone_behaviors`` maps a zone to its insert behavior: ``"ok"`` (default), ``"stockout"`` (the
    operation finishes with a stockout error, no VM), ``"running"`` (accepted, never finishes while
    the adapter waits; a VM appears when ``finish`` is called), or an Exception raised by ``insert``
    itself, optionally as ``("made", exc)`` when the VM is created anyway.
    """

    project: str = "proj"
    zone_behaviors: dict[str, Any] = field(default_factory=dict)
    instances: dict[tuple[str, str], Any] = field(default_factory=dict)
    operations: list[dict] = field(default_factory=list)
    # The image ID GCE reports for each requested image URI (``default_image_id`` otherwise; None: not said).
    image_ids: dict[str, str] = field(default_factory=dict)
    default_image_id: str | None = "9"
    boot_images: dict[tuple[str, str], str | None] = field(default_factory=dict)
    calls: list[tuple[str, dict]] = field(default_factory=list)
    get_failures: int = 0
    _ids: Any = field(default_factory=lambda: itertools.count(4242))
    pending: dict[tuple[str, str], Any] = field(default_factory=dict)
    delete_error: Exception | None = None
    # The service account the adapter's credentials act as (a delete operation's ``user``).
    caller: str = "bioaf-app@proj.iam.gserviceaccount.com"

    # InstancesClient
    def insert(self, project, zone, instance_resource):
        self.calls.append(("insert", {"project": project, "zone": zone, "instance": instance_resource}))
        behavior = self.zone_behaviors.get(zone, "ok")
        name = instance_resource.name
        if isinstance(behavior, tuple) and behavior[0] == "made":
            self._make(zone, instance_resource)
            # As GCE reports it: the insert names the VM it made (its immutable ID).
            made = self.instances[(zone, name)].id
            self.operations.append(
                {
                    "zone": zone,
                    "name": name,
                    "status": "DONE",
                    "error": None,
                    "target_id": made,
                    "insert_time": datetime.now(timezone.utc).isoformat(),
                }
            )
            raise behavior[1]
        if isinstance(behavior, Exception):
            raise behavior
        # As GCE reports every operation: when it was inserted (``insert_time``, RFC 3339).
        op_row = {
            "zone": zone,
            "name": name,
            "status": "DONE",
            "error": None,
            "insert_time": datetime.now(timezone.utc).isoformat(),
        }
        if behavior == "stockout":
            op_row["error"] = "ZONE_RESOURCE_POOL_EXHAUSTED"
        elif behavior == "quota":
            op_row["error"] = "QUOTA_EXCEEDED"
        elif behavior == "running":
            op_row["status"] = "RUNNING"
            self.pending[(zone, name)] = instance_resource
        else:
            self._make(zone, instance_resource)
            op_row["target_id"] = self.instances[(zone, name)].id
        self.operations.append(op_row)
        return FakeGceOperation(self, zone, name, behavior)

    def finish(self, zone: str, name: str) -> None:
        """A running insert completes and its VM appears."""
        resource = self.pending.pop((zone, name))
        self._make(zone, resource)
        for op in self.operations:
            if op["zone"] == zone and op["name"] == name and op["status"] == "RUNNING":
                op["status"] = "DONE"

    def _make(self, zone: str, resource) -> None:
        from google.cloud import compute_v1

        inst = compute_v1.Instance()
        inst.name = resource.name
        inst.id = next(self._ids)
        inst.status = "PROVISIONING"
        inst.zone = f"https://www.googleapis.com/compute/v1/projects/{self.project}/zones/{zone}"
        inst.labels = dict(resource.labels)
        inst.machine_type = resource.machine_type
        inst.guest_accelerators = list(resource.guest_accelerators)
        inst.disks = list(resource.disks)
        for disk in inst.disks:
            if disk.boot:
                # The boot disk GCE made from the requested image (a disk named after the instance).
                source = disk.initialize_params.source_image
                disk.source = (
                    f"https://www.googleapis.com/compute/v1/projects/{self.project}/zones/{zone}/disks/{resource.name}"
                )
                self.boot_images[(zone, resource.name)] = self.image_ids.get(source, self.default_image_id)
        iface = compute_v1.NetworkInterface()
        requested = list(resource.network_interfaces or [])
        network = requested[0].network if requested else "global/networks/default"
        # GCE answers with the network's full URL.
        iface.network = f"https://www.googleapis.com/compute/v1/projects/{self.project}/{network}"
        iface.network_i_p = "10.128.0.5"
        iface.access_configs = [compute_v1.AccessConfig()]
        inst.network_interfaces = [iface]
        inst.metadata = resource.metadata
        self.instances[(zone, resource.name)] = inst

    def boot(self, zone: str, name: str, ip: str = "34.1.2.3") -> None:
        inst = self.instances[(zone, name)]
        inst.status = "RUNNING"
        inst.network_interfaces[0].access_configs[0].nat_i_p = ip

    def get(self, project, zone, instance=None, disk=None, operation=None, machine_type=None, accelerator_type=None):
        from google.api_core.exceptions import NotFound, ServiceUnavailable

        if machine_type is not None or accelerator_type is not None:
            # MachineTypesClient / AcceleratorTypesClient.get: offered in every zone, x86-64.
            from types import SimpleNamespace

            self.calls.append(
                ("get_type", {"zone": zone, "machine_type": machine_type, "accelerator": accelerator_type})
            )
            return SimpleNamespace(name=machine_type or accelerator_type, architecture="")

        if operation is not None:  # ZoneOperationsClient.get: one recorded operation by name
            self.calls.append(("get_operation", {"project": project, "zone": zone, "operation": operation}))
            for op in self.operations:
                if op["zone"] == zone and (op.get("op_name") or f"operation-{zone}-{op['name']}") == operation:
                    return _OpRow(op, self.project)
            raise NotFound(f"{operation} not found")

        if disk is not None:  # DisksClient.get: the boot disk and the image it was made from
            from google.cloud import compute_v1

            self.calls.append(("get_disk", {"project": project, "zone": zone, "disk": disk}))
            if (zone, disk) not in self.boot_images:
                raise NotFound(f"{disk} not found")
            found_disk = compute_v1.Disk()
            found_disk.name = disk
            image_id = self.boot_images[(zone, disk)]
            if image_id is not None:
                found_disk.source_image_id = image_id
            return found_disk
        self.calls.append(("get", {"project": project, "zone": zone, "instance": instance}))
        if project != self.project:
            raise NotFound(f"{instance} not found in {project}")  # another project has no such VM
        if self.get_failures:
            self.get_failures -= 1
            raise ServiceUnavailable("try later")
        found = self.instances.get((zone, instance))
        if found is None:
            raise NotFound(f"{instance} not found")
        return found

    def delete(self, project, zone, instance):
        self.calls.append(("delete", {"project": project, "zone": zone, "instance": instance}))
        if self.delete_error:
            raise self.delete_error
        gone = self.instances.pop((zone, instance), None)
        self.operations.append(
            {
                "zone": zone,
                "name": instance,
                "type": "delete",
                "status": "DONE",
                "error": None,
                "target_id": getattr(gone, "id", 0),
                "user": self.caller,
                "insert_time": datetime.now(timezone.utc).isoformat(),
                "op_name": f"operation-{zone}-{instance}-delete",
            }
        )
        op = FakeGceOperation(self, zone, instance, "ok")
        op.name = f"operation-{zone}-{instance}-delete"
        return op

    def aggregated_list(self, request):
        self.calls.append(("aggregated_list", {"request": request}))

        class _Scoped:
            def __init__(self, instances):
                self.instances = instances

        by_zone: dict[str, list] = {}
        for (zone, _name), inst in self.instances.items():
            by_zone.setdefault(f"zones/{zone}", []).append(inst)
        return iter([(z, _Scoped(v)) for z, v in by_zone.items()])

    def list(self, request=None, *, project=None, zone=None):
        """The real SDK signature (``test_the_gce_double_accepts_only_what_the_sdk_accepts``): a filter
        travels only inside the request. ``ListInstancesRequest``: the zone's VMs matching an ``id = N``
        filter. ``ListZoneOperationsRequest``: operations matching the filter's targetLink."""
        from google.cloud import compute_v1

        if isinstance(request, compute_v1.ListInstancesRequest) or request is None:
            if (request.project if request is not None else project) != self.project:
                return iter([])
            zone = request.zone if request is not None else zone
            flt = request.filter if request is not None else ""
            self.calls.append(("list_instances", {"zone": zone, "filter": flt}))
            wanted = flt.split("=", 1)[1].strip() if "=" in (flt or "") else None
            return iter(
                [i for (z, _n), i in self.instances.items() if z == zone and (wanted is None or str(i.id) == wanted)]
            )
        self.calls.append(("list_operations", {"request": request}))
        rows = []
        import re

        by_id = re.search(r'targetId = "?(\d+)"?', request.filter or "")
        for op in self.operations:
            if op["zone"] != request.zone:
                continue
            if by_id is not None:
                # GCE filters on the immutable ID whatever the VM is called now.
                if str(op.get("target_id") or "") != by_id.group(1):
                    continue
            elif f"/instances/{op['name']}" not in (request.filter or ""):
                continue
            if f'operationType = "{op.get("type", "insert")}"' not in (request.filter or ""):
                continue
            row = _OpRow(op, self.project)
            rows.append(row)
        return iter(rows)

    def inserts(self) -> "builtins.list[dict]":
        return [kw for op, kw in self.calls if op == "insert"]


class _OpRow:
    def __init__(self, op: dict, project: str = "proj"):
        self.status = op["status"]
        self.error = _OpError(op["error"]) if op["error"] else None
        self.target_id = op.get("target_id", 0)
        self.insert_time = op.get("insert_time", "")
        self.user = op.get("user", "")
        self.operation_type = op.get("type", "insert")
        # As the SDK's Operation reports it: its own name (the reference a request records).
        self.name = op.get("op_name") or f"operation-{op['zone']}-{op['name']}"
        where = op.get("project", project)
        self.target_link = (
            f"https://www.googleapis.com/compute/v1/projects/{where}/zones/{op['zone']}/instances/{op['name']}"
        )


class _OpError:
    def __init__(self, code: str):
        self.errors = [type("E", (), {"code": code, "message": code})()]

    def __bool__(self) -> bool:
        return True


def patch_gce(gce: FakeGce, provider) -> list:
    """Context managers that route the GCE adapter's clients and credentials to ``gce``."""
    from unittest.mock import MagicMock, patch

    from types import SimpleNamespace

    # RegionsClient.get: the region has every zone a launch may try (the established candidates).
    regions = MagicMock()
    regions.get.side_effect = lambda project, region, **_kw: SimpleNamespace(
        zones=[f"https://www.googleapis.com/compute/v1/projects/{project}/zones/{region}-{s}" for s in "bcfa"]
    )
    return [
        patch("google.cloud.compute_v1.RegionsClient", return_value=regions),
        patch("google.cloud.compute_v1.InstancesClient", return_value=gce),
        patch("google.cloud.compute_v1.ZoneOperationsClient", return_value=gce),
        patch("google.cloud.compute_v1.DisksClient", return_value=gce),
        patch.object(provider, "_get_gcp_credentials", return_value=MagicMock(service_account_email=gce.caller)),
        patch("google.cloud.compute_v1.MachineTypesClient", return_value=gce),
        patch("google.cloud.compute_v1.AcceleratorTypesClient", return_value=gce),
        # An insert still running is waited on briefly (polled, as in production, just faster).
        patch("app.adapters.work_nodes.gce.INSERT_WAIT_SECONDS", 0.3),
        patch("app.adapters.work_nodes.gce.INSERT_POLL_INTERVAL", 0.01),
    ]


Behavior = Callable[..., Any]


def adapter_double(name: str = "work node adapter"):
    """A mocked Work Node adapter for service tests.

    Its image inspection reports one verified, owned image (a launch pins its image first), its launch
    target is one zone, and ``send_request`` delegates to ``launch_vm`` so a test sets
    ``adapter.launch_vm`` (a VmInfo, or an exception for an unanswered request) as before. A bound
    instance reads as still booting, so readiness never changes a test's node on its own.
    """
    from unittest.mock import AsyncMock, MagicMock

    from app.adapters.models import ServiceState
    from app.platform.vm_image_policy import VmImageFacts
    from app.platform.work_node_inventory import (
        InstanceObservation,
        LaunchTarget,
        ManagedInstance,
        Placement,
        RequestOutcome,
    )

    adapter = MagicMock(name=name)
    adapter.is_local = False  # a real backend: it states it has VMs
    adapter.inspect_image = AsyncMock(
        return_value=[VmImageFacts(image_id="image-1", name="image", owned=True, private=True, available=True)]
    )
    adapter.launch_discovery = AsyncMock(return_value=None)
    adapter.launch_target = AsyncMock(
        return_value=LaunchTarget("gce", "proj", "us-central1", (Placement(zone="us-central1-b"),))
    )
    adapter.offered_zones = AsyncMock(return_value=None)
    adapter.incompatible_image = AsyncMock(return_value=None)
    adapter.observe_instance = AsyncMock(return_value=InstanceObservation(state="pending"))
    adapter.readiness_failure = AsyncMock(return_value=("unknown", "did not start"))

    async def send_request(vm_spec, placement, *, idempotency=None, report=None):
        info = await adapter.launch_vm(vm_spec)
        details = getattr(info, "provider_details", None) or {}
        return RequestOutcome(
            "created",
            instance=ManagedInstance(
                name=info.instance_name,
                session_id=str(vm_spec.get("session_id")),
                # A provider creates the VM in the zone it was asked for (``launch_vm``'s zone is a placeholder).
                zone=placement.zone,
                # As the production adapters' local mode reports it: a simulated VM's name is its identity.
                provider_instance_id=details.get("provider_instance_id")
                or (info.instance_name if info.status == ServiceState.RUNNING else None),
                launch_attempt_id=vm_spec.get("launch_attempt_id"),
            ),
            detail="local" if info.status == ServiceState.RUNNING else None,
        )

    adapter.send_request = AsyncMock(side_effect=send_request)
    return adapter


def stop_double(adapter):
    """Drive a mocked adapter's Stop primitives from ``adapter.stop_result`` (a TerminationResult, an
    exception, or a list of them for successive Stops), for service tests of Stop accounting.

    ``stop_failure`` save_failed: the save is not proven; delete_unconfirmed: the VM is still running
    after deletion was requested; state_unknown: the instance cannot be read; none: saved (its
    ``output_files`` are the committed inventory) and deleted. An exception is raised by the read.
    The save itself is proven in tests/test_work_node_save.py. Use as a context manager.
    """
    import contextlib
    from unittest.mock import AsyncMock, patch

    from app.adapters.models import TerminationResult
    from app.platform.work_node_inventory import InstanceObservation
    from app.services import work_node_stop

    adapter.stop_result = TerminationResult()
    adapter.saves = []
    state = {"current": None, "deleted": False}

    def current():
        if state["current"] is None:
            value = adapter.stop_result
            if isinstance(value, list):
                value = value.pop(0) if len(value) > 1 else value[0]
            state["current"] = value
            state["deleted"] = False
        return state["current"]

    async def observe(binding, **_kw):
        result = current()
        if isinstance(result, Exception):
            state["current"] = None
            raise result
        if state["deleted"] and result.stop_failure != "delete_unconfirmed":
            state["current"] = None
            return InstanceObservation(state="absent", absence_proven=True)
        if result.stop_failure == "state_unknown":
            state["current"] = None
            return InstanceObservation(state="unknown")
        return InstanceObservation(
            state="running", identity_matches=True, external_address="34.1.2.3", internal_address="10.0.0.5"
        )

    async def delete(binding, **_kw):
        state["deleted"] = True
        if current().stop_failure == "delete_unconfirmed":
            state["current"] = None
        return True

    async def save(**kwargs):
        adapter.saves.append(kwargs)
        result = current()
        if result.stop_failure == "save_failed":
            state["current"] = None
            return work_node_stop.SaveResult(False, "save_failed")
        files = tuple(
            work_node_stop.SavedFile(
                path=o.storage_uri.split("/outputs/", 1)[-1] if "/outputs/" in o.storage_uri else o.filename,
                uri=o.storage_uri,
                size=o.size_bytes or 0,
                version="v1",
                md5="0" * 32,
                method="native_md5",
                ident="1:1:1:1",
            )
            for o in result.output_files
        )
        return work_node_stop.SaveResult(True, files=files)

    adapter.observe_instance = AsyncMock(side_effect=observe)
    adapter.delete_instance = AsyncMock(side_effect=delete)
    adapter.output_sync_command = lambda prefix: f"sync {prefix}"
    stack = contextlib.ExitStack()
    stack.enter_context(patch.object(work_node_stop, "save_with_recovery", side_effect=save))
    stack.enter_context(patch.object(work_node_stop, "revalidate_save", AsyncMock(return_value=None)))
    # The double's saved inventory has no stored objects: its versions stand as held (the real check is
    # proven in tests/test_work_node_file_work.py).
    from types import SimpleNamespace

    from app.services.session_output_service import SessionOutputService

    real_entries = SessionOutputService.saved_entries

    async def held_entries(adapter, files, published, *, recovered):
        held = SimpleNamespace(object_identity=AsyncMock(side_effect=lambda uri: _held(uri, files)))
        return await real_entries(held, files, published, recovered=recovered)

    stack.enter_context(patch.object(SessionOutputService, "saved_entries", side_effect=held_entries))
    stack.enter_context(patch.object(SessionOutputService, "still_verified", AsyncMock(return_value=[])))
    stack.enter_context(patch.object(work_node_stop, "DELETE_POLL_INTERVAL", 0))
    stack.enter_context(patch.object(work_node_stop, "DELETE_POLLS", 2))
    return stack


def _held(uri: str, files):
    """The double's saved object at ``uri``, as still holding the version its save recorded."""
    from app.adapters.models import ObjectIdentity

    f = next(f for f in files if f["uri"] == uri)
    return ObjectIdentity(uri=uri, size_bytes=int(f["size"]), version=f["version"])


async def seed_working_bucket(session, name: str = "bioaf-working") -> None:
    """The working bucket a Stop saves to (``working_bucket_name``)."""
    from sqlalchemy import text

    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES ('working_bucket_name', :v) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        ),
        {"v": name},
    )
    await session.commit()


def local_node_command(*, calls: list | None = None, expect_keys: dict | None = None):
    """``run_node_command`` for a node whose bioaf-sync commands run in a local shell.

    Streams the command's output as the real one does with ``on_started``: the wrapper's start line is
    acknowledged as soon as it arrives, before the command ends.
    """
    import asyncio

    async def run_node_command(address, *, command, stdin=None, timeout=300, max_output=None, on_started=None, **keys):
        if calls is not None:
            calls.append(command)
        if expect_keys is not None:
            assert keys == expect_keys
        proc = await asyncio.create_subprocess_exec(
            "bash", "-c", command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE
        )
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(stdin or b"")
        proc.stdin.close()
        received = bytearray()
        acknowledged = False
        while chunk := await proc.stdout.read(65536):
            received.extend(chunk)
            if on_started is not None and not acknowledged and received.startswith(b"started\n"):
                acknowledged = True
                await on_started()
        await proc.wait()
        return proc.returncode, bytes(received)

    return run_node_command


def reserve(node):
    """Stamp a hand-built row's launch journal with the contract a real reservation records with its target
    (``reservation``: the row's own ``launch_doc``), as ``launch_work_node`` does. Rows without a target (legacy
    version 1 launches) record none; a journal already carrying one (or a test's deliberate absence through
    ``"reservation": None``) is left as it is."""
    from app.platform.work_node_inventory import LOCAL_NODE_PREFIX
    from app.platform.work_node_journal import launch_doc

    metadata = node.provider_metadata or {}
    journal = metadata.get("launch_journal") if isinstance(metadata, dict) else None
    if isinstance(journal, dict) and journal.get("version") == 2 and "sent" not in journal:
        # Every opened request is counted with it (``sent``): a fixture's list is everything it sent.
        requests = journal.get("requests")
        journal = {**journal, "sent": len(requests) if isinstance(requests, list) else 0}
        node.provider_metadata = metadata = {**metadata, "launch_journal": journal}
    if isinstance(journal, dict) and journal.get("version") == 2 and "target" not in journal:
        # Every version 2 journal is a reservation's, which records its target: a fixture that names none gets
        # the one that constrains nothing beyond what the row already says (a local node is simulated).
        simulated = str(getattr(node, "gce_instance_name", "") or "").startswith(LOCAL_NODE_PREFIX)
        journal = {**journal, "target": {"simulated": simulated}}
        node.provider_metadata = metadata = {**metadata, "launch_journal": journal}
    if (
        isinstance(journal, dict)
        and journal.get("version") == 2
        and journal.get("requests") == []
        and getattr(node, "gce_instance_name", None)
    ):
        # A bound VM's launch recorded the answer that made it: a fixture bound with no request gets that one.
        target = journal.get("target") if isinstance(journal.get("target"), dict) else {}
        first = next(
            (
                p
                for p in (target.get("placements") if isinstance(target.get("placements"), list) else [])
                if isinstance(p, dict)
            ),
            None,
        )
        # Sent to the launch's first placement, under that placement's own key.
        key = str((first or {}).get("subnet_id") or (first or {}).get("zone") or "answer") if first else "answer"
        answer = {"key": key, "state": "created", "zone": getattr(node, "gce_zone", None)}
        if getattr(node, "provider_instance_id", None):
            answer["instance_id"] = str(node.provider_instance_id)
        journal = {**journal, "requests": [{k: v for k, v in answer.items() if v is not None}], "sent": 1}
        node.provider_metadata = metadata = {**metadata, "launch_journal": journal}
    if isinstance(journal, dict) and journal.get("version") == 2 and "answer" not in journal:
        # The bind that recorded (or, for a fixture bound later, records) the VM records the created request it
        # read (``answer``), carrying the correlation a real reply records: the token the launch derives for its
        # placement, the GCE insert operation, the EC2 immutable ID (only fields the fixture left out).
        from app.platform.work_node_journal import candidate_key

        requests = [dict(r) if isinstance(r, dict) else r for r in journal.get("requests") or []]
        created = [r for r in requests if isinstance(r, dict) and r.get("state") == "created"]
        if len(created) == 1:
            (answer,) = created
            target = journal.get("target") if isinstance(journal.get("target"), dict) else {}
            placements = [
                p
                for p in (target.get("placements") if isinstance(target.get("placements"), list) else [])
                if isinstance(p, dict)
            ]
            keys = [str(p.get("subnet_id") or p.get("zone") or i) for i, p in enumerate(placements)]
            attempt = getattr(node, "launch_attempt_id", None)
            if "idempotency" not in answer and attempt and str(answer.get("key")) in keys:
                answer["idempotency"] = candidate_key(str(attempt), keys.index(str(answer.get("key"))))
            if target.get("provider") == "gce" and not answer.get("operation"):
                answer["operation"] = f"operation-{answer.get('zone')}-fixture"
            if target.get("provider") == "ec2" and not answer.get("instance_id") and node.provider_instance_id:
                answer["instance_id"] = str(node.provider_instance_id)
            journal = {**journal, "requests": requests, "answer": dict(answer)}
            node.provider_metadata = metadata = {**metadata, "launch_journal": journal}
    if isinstance(journal, dict) and isinstance(journal.get("target"), dict) and "reservation" not in journal:
        node.provider_metadata = {**metadata, "launch_journal": {**journal, "reservation": launch_doc(node)}}
    return node


def facts_from_outcome(outcome, requests):
    """The provider facts that settle to ``outcome`` (a ``LaunchOutcome``) for ``requests``: how tests script what a
    provider read now that providers report facts and ``work_node_evidence.launch_verdict`` decides."""
    from app.platform.work_node_evidence import (
        DELETION_DELETED,
        DELETION_NONE,
        REQUEST_MADE,
        REQUEST_REFUSED,
        REQUEST_UNKNOWN,
        InstanceFact,
        LaunchFacts,
    )
    from app.platform.work_node_journal import coerce_requests

    live = [r for r in coerce_requests(requests) if r.state != "refused"]
    state = getattr(outcome, "state", "unknown")
    if state == "none":
        return LaunchFacts(requests={r.key: REQUEST_REFUSED for r in live})
    instance = getattr(outcome, "instance", None)
    if state in ("created", "removed") and instance is not None and live:
        zone = str(instance.zone or "").rsplit("/", 1)[-1]
        owner = next((r for r in live if str(r.zone or "").rsplit("/", 1)[-1] == zone), live[0])
        ids = [str(instance.provider_instance_id)] if state == "created" else sorted(outcome.removed)
        facts = tuple(
            InstanceFact(
                id=iid,
                request_key=owner.key,
                tied=True,
                visible=state == "created",
                deletion=DELETION_NONE if state == "created" else DELETION_DELETED,
                name=instance.name,
                zone=instance.zone,
                session_id=instance.session_id,
                launch_attempt_id=instance.launch_attempt_id,
                answered_by=instance.answered_by,
                native_type=instance.native_type,
                image_id=instance.image_id,
                state=instance.state,
            )
            for iid in ids
        )
        return LaunchFacts(
            instances=facts, requests={r.key: (REQUEST_MADE if r is owner else REQUEST_REFUSED) for r in live}
        )
    return LaunchFacts(requests={r.key: REQUEST_UNKNOWN for r in live})


def launch_facts_mock(outcome=None, *, side_effect=None):
    """An ``AsyncMock`` for a provider's ``launch_facts`` that reports the facts settling to ``outcome`` (or to what
    ``side_effect``, an old-style settle coroutine or an exception, returns or raises)."""
    from unittest.mock import AsyncMock

    async def facts(requests, *, session_id=None, attempt_id=None, deployment=None, report=None, inventory=False):
        result = outcome
        if isinstance(side_effect, BaseException) or (
            isinstance(side_effect, type) and issubclass(side_effect, BaseException)
        ):
            raise side_effect
        if side_effect is not None:
            result = await side_effect(requests, session_id=session_id, attempt_id=attempt_id, deployment=deployment)
        return facts_from_outcome(result, requests)

    return AsyncMock(side_effect=facts)
