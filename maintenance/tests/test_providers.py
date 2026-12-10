"""Provider adapters for the maintenance coordinator (dec-sec step 00).

GCP: Compute Engine REST, authenticated as the maintenance service account. Snapshots live in the separate
recovery project; restore creates disks from them in the application project and swaps them onto the
stopped original VM with the same device names and boot flag, keeping the displaced disks.
AWS: EC2 through an injected client (boto3 in deployment). Snapshots carry the recovery ownership tag
(never the installation tag the app may delete) and a governance-mode Snapshot Lock; restore swaps
volumes on the stopped original instance with the original device names, type and encryption key.
"""

from __future__ import annotations

import re

import pytest

from bioaf_maintenance.operation import Disk
from bioaf_maintenance.providers import aws as aws_provider
from bioaf_maintenance.providers import gcp as gcp_provider


class FakeHttp:
    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def __call__(self, method, url, body=None):
        self.calls.append((method, url, body))
        for (m, fragment), answer in self.answers.items():
            if m == method and fragment in url:
                return answer(body) if callable(answer) else answer
        return {}


GCP_INSTANCE = {
    "status": "RUNNING",
    "disks": [
        {
            "source": "https://www.googleapis.com/compute/v1/projects/app-p/zones/us-central1-a/disks/bioaf",
            "deviceName": "persistent-disk-0",
            "boot": True,
        },
        {
            "source": "https://www.googleapis.com/compute/v1/projects/app-p/zones/us-central1-a/disks/bioaf-data",
            "deviceName": "data",
            "boot": False,
        },
    ],
}


def gcp(answers=None):
    base = {("GET", "/instances/bioaf"): GCP_INSTANCE}
    base.update(answers or {})
    http = FakeHttp(base)
    return gcp_provider.GcpProvider(
        http=http,
        app_project="app-p",
        zone="us-central1-a",
        instance="bioaf",
        recovery_project="rec-p",
        installation_id="inst-1",
    ), http


def test_gcp_lists_every_attached_disk_with_device_and_boot_flag():
    provider, _ = gcp()
    assert provider.disks() == [
        Disk(id="bioaf", device="persistent-disk-0", boot=True),
        Disk(id="bioaf-data", device="data", boot=False),
    ]


def test_gcp_stop_and_start_act_only_on_the_installation_vm():
    provider, http = gcp()
    provider.stop_instance()
    provider.start_instance()
    assert [c[:2] for c in http.calls] == [
        ("POST", "https://compute.googleapis.com/compute/v1/projects/app-p/zones/us-central1-a/instances/bioaf/stop"),
        ("POST", "https://compute.googleapis.com/compute/v1/projects/app-p/zones/us-central1-a/instances/bioaf/start"),
    ]


GCP_NAME = re.compile(r"[a-z]([-a-z0-9]{0,61}[a-z0-9])?")
GCP_LABEL = re.compile(r"[a-z0-9_-]{0,63}")


def test_gcp_snapshots_are_created_in_the_recovery_project_with_recovery_labels():
    provider, http = gcp({("GET", "/global/snapshots/"): missing})
    sid = provider.create_snapshot(Disk("bioaf", "persistent-disk-0", True), "op-123456789abc-24.04")
    method, url, body = http.calls[-1]
    assert method == "POST"
    assert url == "https://compute.googleapis.com/compute/v1/projects/rec-p/global/snapshots"
    assert body["sourceDisk"] == "projects/app-p/zones/us-central1-a/disks/bioaf"
    assert body["labels"]["bioaf-recovery"] == "inst-1"
    assert "bioaf-installation" not in body["labels"]
    assert sid == body["name"]


@pytest.mark.parametrize(
    "label,device",
    [
        ("op-123456789abc-24.04", "persistent-disk-0"),
        ("op-123456789abc-26.04", "Data_Disk.2"),
        ("op-123456789abc-24.04", "a-very-long-device-name-that-would-push-the-snapshot-name-past-the-limit"),
    ],
)
def test_gcp_snapshot_names_and_labels_follow_compute_engine_rules(label, device):
    provider, http = gcp({("GET", "/global/snapshots/"): missing})
    name = provider.create_snapshot(Disk("bioaf", device, True), label)
    assert GCP_NAME.fullmatch(name), name
    body = http.calls[-1][2]
    assert all(GCP_LABEL.fullmatch(v) for v in body["labels"].values()), body["labels"]


def test_gcp_snapshot_names_are_stable_so_a_repeated_request_finds_the_first_snapshot():
    provider, http = gcp({("GET", "/global/snapshots/"): missing})
    disk = Disk("bioaf", "persistent-disk-0", True)
    name = provider.create_snapshot(disk, "op-1-24.04")
    other = provider.create_snapshot(Disk("bioaf-data", "data", False), "op-1-24.04")
    assert name != other
    again, http2 = gcp({("GET", f"/global/snapshots/{name}"): {"name": name, "status": "READY"}})
    assert again.create_snapshot(disk, "op-1-24.04") == name
    assert not any(m == "POST" for m, _, _ in http2.calls)


def missing(body=None):
    raise gcp_provider.HttpError(404)


@pytest.mark.parametrize(
    "status,state", [("READY", "ready"), ("CREATING", "pending"), ("UPLOADING", "pending"), ("FAILED", "failed")]
)
def test_gcp_snapshot_state(status, state):
    provider, _ = gcp({("GET", "/global/snapshots/s1"): {"status": status}})
    assert provider.snapshot_state("s1") == state


def test_gcp_protection_is_the_separate_recovery_project():
    provider, _ = gcp(
        {("GET", "/global/snapshots/s1"): {"status": "READY", "selfLink": "projects/rec-p/global/snapshots/s1"}}
    )
    provider.protect_snapshot("s1")
    assert provider.snapshot_protected("s1")
    provider2, _ = gcp(
        {("GET", "/global/snapshots/s1"): {"status": "READY", "selfLink": "projects/app-p/global/snapshots/s1"}}
    )
    assert not provider2.snapshot_protected("s1")


class GcpWorld:
    """A stateful Compute Engine stand-in: disks, the instance's attachments, and snapshots."""

    def __init__(self):
        self.disks = {"bioaf": "READY", "bioaf-data": "READY"}
        self.attached = {"persistent-disk-0": "bioaf", "data": "bioaf-data"}
        self.calls = []

    def __call__(self, method, url, body=None):
        self.calls.append((method, url, body))
        base = "https://compute.googleapis.com/compute/v1/projects/app-p/zones/us-central1-a"
        if method == "GET" and url == f"{base}/instances/bioaf":
            return {
                "status": "TERMINATED",
                "disks": [
                    {"source": f"{base}/disks/{d}", "deviceName": dev, "boot": dev == "persistent-disk-0"}
                    for dev, d in self.attached.items()
                ],
            }
        if method == "GET" and url.startswith(f"{base}/disks/"):
            name = url.rsplit("/", 1)[-1]
            if name not in self.disks:
                raise gcp_provider.HttpError(404)
            return {"name": name, "status": self.disks[name]}
        if method == "POST" and url == f"{base}/disks":
            if body["name"] in self.disks:
                raise gcp_provider.HttpError(409)
            self.disks[body["name"]] = "READY"
            return {}
        if method == "POST" and "/detachDisk?deviceName=" in url:
            self.attached.pop(url.split("deviceName=")[1], None)
            return {}
        if method == "POST" and url.endswith("/attachDisk"):
            self.attached[body["deviceName"]] = body["source"].rsplit("/", 1)[-1]
            return {}
        raise AssertionError((method, url))


def gcp_world():
    world = GcpWorld()
    return gcp_provider.GcpProvider(
        http=world,
        app_project="app-p",
        zone="us-central1-a",
        instance="bioaf",
        recovery_project="rec-p",
        installation_id="inst-1",
    ), world


ENTRY = {
    "name": "bioaf-restored-op-1-0",
    "snapshot": "s-boot",
    "original": "bioaf",
    "device": "persistent-disk-0",
    "boot": True,
}


def test_gcp_restore_steps_swap_a_disk_keeping_the_device_name_boot_flag_and_old_disk():
    provider, world = gcp_world()
    new = provider.create_restored_disk(ENTRY, "rp-op-1-24.04")
    create = next(b for m, u, b in world.calls if m == "POST" and u.endswith("/disks"))
    assert create["sourceSnapshot"] == "projects/rec-p/global/snapshots/s-boot"
    assert all(GCP_LABEL.fullmatch(v) for v in create["labels"].values())
    assert provider.disk_ready(new)
    assert provider.attached_disk("persistent-disk-0") == "bioaf"
    provider.detach_disk("persistent-disk-0")
    assert provider.attached_disk("persistent-disk-0") is None
    provider.attach_disk(new, "persistent-disk-0", True)
    attach = next(b for m, u, b in world.calls if u.endswith("/attachDisk"))
    assert attach["deviceName"] == "persistent-disk-0" and attach["boot"] is True
    assert provider.attached_disk("persistent-disk-0") == new
    assert "bioaf" in world.disks
    assert not any(m == "DELETE" for m, _, _ in world.calls)


def test_gcp_restore_steps_are_idempotent():
    provider, world = gcp_world()
    first = provider.create_restored_disk(ENTRY, "rp-1")
    assert provider.create_restored_disk(ENTRY, "rp-1") == first
    assert sum(1 for m, u, _ in world.calls if m == "POST" and u.endswith("/disks")) == 1
    provider.detach_disk("persistent-disk-0")
    provider.detach_disk("persistent-disk-0")
    assert sum(1 for _, u, _ in world.calls if "detachDisk" in u) == 1


# -- AWS ---------------------------------------------------------------------------------------------


class FakeEc2:
    def __init__(self):
        self.calls = []
        self.state = "running"
        self.mappings = {"/dev/sda1": ("vol-root", "attached"), "/dev/sdf": ("vol-data", "attached")}
        self.volumes = {"vol-root": {"State": "in-use", "Tags": []}, "vol-data": {"State": "in-use", "Tags": []}}
        self.snapshots = {}
        self.public_ip = None
        self.elastic = []

    def describe_addresses(self, **kw):
        self._rec("describe_addresses", **kw)
        return {"Addresses": list(self.elastic)}

    def _rec(self, name, **kw):
        self.calls.append((name, kw))

    def describe_instances(self, **kw):
        self._rec("describe_instances", **kw)
        return {
            "Reservations": [
                {
                    "Instances": [
                        {
                            "State": {"Name": self.state},
                            **({"PublicIpAddress": self.public_ip} if self.public_ip else {}),
                            "Placement": {"AvailabilityZone": "us-east-1a"},
                            "RootDeviceName": "/dev/sda1",
                            "BlockDeviceMappings": [
                                {"DeviceName": dev, "Ebs": {"VolumeId": vol, "Status": status}}
                                for dev, (vol, status) in self.mappings.items()
                            ],
                        }
                    ]
                }
            ]
        }

    def stop_instances(self, **kw):
        self._rec("stop_instances", **kw)

    def start_instances(self, **kw):
        self._rec("start_instances", **kw)

    @staticmethod
    def _matches(tags, filters):
        have = {(t["Key"], t["Value"]) for t in tags}
        return all((f["Name"][4:], v) in have for f in filters if f["Name"].startswith("tag:") for v in f["Values"][:1])

    def create_snapshot(self, **kw):
        self._rec("create_snapshot", **kw)
        sid = f"snap-{kw['VolumeId']}-{len(self.snapshots)}"
        self.snapshots[sid] = {"SnapshotId": sid, "State": "pending", "Tags": kw["TagSpecifications"][0]["Tags"]}
        return {"SnapshotId": sid}

    def describe_snapshots(self, **kw):
        self._rec("describe_snapshots", **kw)
        if "Filters" in kw:
            return {"Snapshots": [s for s in self.snapshots.values() if self._matches(s["Tags"], kw["Filters"])]}
        return {"Snapshots": [{"State": "completed", "VolumeId": "vol-root"}]}

    def lock_snapshot(self, **kw):
        self._rec("lock_snapshot", **kw)

    def describe_locked_snapshots(self, **kw):
        self._rec("describe_locked_snapshots", **kw)
        return {"Snapshots": [{"LockState": "governance"}]}

    def describe_volumes(self, **kw):
        self._rec("describe_volumes", **kw)
        if "Filters" in kw:
            return {
                "Volumes": [
                    {"VolumeId": v, **rec}
                    for v, rec in self.volumes.items()
                    if self._matches(rec["Tags"], kw["Filters"])
                ]
            }
        vid = kw["VolumeIds"][0]
        return {
            "Volumes": [
                {
                    "VolumeId": vid,
                    "State": self.volumes[vid]["State"],
                    "VolumeType": "gp3",
                    "Encrypted": True,
                    "KmsKeyId": "arn:kms:key/1",
                    "Iops": 3000,
                    "Throughput": 125,
                }
            ]
        }

    def create_volume(self, **kw):
        self._rec("create_volume", **kw)
        vid = f"vol-new-{kw['SnapshotId']}"
        self.volumes[vid] = {"State": "available", "Tags": kw["TagSpecifications"][0]["Tags"]}
        return {"VolumeId": vid}

    def detach_volume(self, **kw):
        self._rec("detach_volume", **kw)
        for dev, (vol, _) in list(self.mappings.items()):
            if vol == kw["VolumeId"]:
                del self.mappings[dev]
                self.volumes[vol]["State"] = "available"

    def attach_volume(self, **kw):
        self._rec("attach_volume", **kw)
        self.mappings[kw["Device"]] = (kw["VolumeId"], "attached")
        self.volumes[kw["VolumeId"]]["State"] = "in-use"


def aws():
    ec2 = FakeEc2()
    return aws_provider.AwsProvider(ec2=ec2, instance_id="i-1", installation_id="inst-1"), ec2


def test_aws_lists_volumes_with_device_names_and_the_root():
    provider, _ = aws()
    assert provider.disks() == [Disk("vol-root", "/dev/sda1", True), Disk("vol-data", "/dev/sdf", False)]


def test_aws_snapshots_carry_the_recovery_tag_never_the_installation_tag():
    provider, ec2 = aws()
    provider.create_snapshot(Disk("vol-root", "/dev/sda1", True), "bioaf-recovery-op-1-24.04")
    name, kw = ec2.calls[-1]
    tags = {t["Key"]: t["Value"] for t in kw["TagSpecifications"][0]["Tags"]}
    assert tags["bioaf:recovery"] == "inst-1"
    assert "bioaf:installation" not in tags


def test_aws_protection_is_a_thirty_day_governance_lock():
    provider, ec2 = aws()
    provider.protect_snapshot("snap-1")
    name, kw = ec2.calls[-1]
    assert name == "lock_snapshot"
    assert kw["LockMode"] == "governance"
    assert kw["LockDuration"] >= 30
    assert provider.snapshot_protected("snap-1")


AWS_ENTRY = {
    "name": "bioaf-restored-op-1-0",
    "snapshot": "snap-root",
    "original": "vol-root",
    "device": "/dev/sda1",
    "boot": True,
}


def test_aws_restore_steps_swap_a_volume_with_the_same_device_type_and_encryption():
    provider, ec2 = aws()
    new = provider.create_restored_disk(AWS_ENTRY, "rp-op-1-24.04")
    create = next(kw for n, kw in ec2.calls if n == "create_volume")
    assert create["SnapshotId"] == "snap-root"
    assert create["AvailabilityZone"] == "us-east-1a" and create["Encrypted"] and create["KmsKeyId"] == "arn:kms:key/1"
    assert create["ClientToken"] == "bioaf-restored-op-1-0"
    assert provider.disk_ready(new)
    assert provider.attached_disk("/dev/sda1") == "vol-root"
    provider.detach_disk("/dev/sda1")
    assert provider.attached_disk("/dev/sda1") is None
    provider.attach_disk(new, "/dev/sda1", True)
    assert provider.attached_disk("/dev/sda1") == new
    assert not any(n.startswith("delete") for n, _ in ec2.calls)


def test_aws_restore_steps_are_idempotent():
    provider, ec2 = aws()
    first = provider.create_restored_disk(AWS_ENTRY, "rp-1")
    assert provider.create_restored_disk(AWS_ENTRY, "rp-1") == first
    assert sum(1 for n, _ in ec2.calls if n == "create_volume") == 1
    ec2.mappings["/dev/sda1"] = ("vol-root", "detaching")
    provider.detach_disk("/dev/sda1")  # already on its way off: not asked again
    assert not any(n == "detach_volume" for n, _ in ec2.calls)


def test_aws_a_repeated_snapshot_request_finds_the_first_snapshot():
    provider, ec2 = aws()
    disk = Disk("vol-root", "/dev/sda1", True)
    first = provider.create_snapshot(disk, "op-1-24.04")
    assert provider.create_snapshot(disk, "op-1-24.04") == first
    assert provider.create_snapshot(Disk("vol-data", "/dev/sdf", False), "op-1-24.04") != first
    assert sum(1 for n, _ in ec2.calls if n == "create_snapshot") == 2


def test_gcp_deleting_a_snapshot_that_is_already_gone_succeeds():
    provider, _ = gcp({("DELETE", "/global/snapshots/s1"): missing})
    provider.delete_snapshot("s1")


def test_aws_deleting_a_snapshot_that_is_already_gone_succeeds():
    provider, ec2 = aws()

    class NotFound(Exception):
        response = {"Error": {"Code": "InvalidSnapshot.NotFound"}}

    def gone(**kw):
        raise NotFound()

    ec2.delete_snapshot = gone
    provider.delete_snapshot("snap-1")

    class Denied(Exception):
        response = {"Error": {"Code": "UnauthorizedOperation"}}

    def denied(**kw):
        raise Denied()

    ec2.delete_snapshot = denied
    with pytest.raises(Denied):
        provider.delete_snapshot("snap-1")


# -- The VM's public address across the recovery point's stop ------------------------------------------------

GCP_EPHEMERAL = {**GCP_INSTANCE, "networkInterfaces": [{"accessConfigs": [{"natIP": "35.1.2.3"}]}]}
ADDRESSES = "/regions/us-central1/addresses"


def test_gcp_a_vm_without_a_public_address_has_nothing_to_keep():
    provider, http = gcp()
    assert provider.public_address() == "kept"
    assert not any(m == "POST" for m, _, _ in http.calls)


def test_gcp_a_reserved_address_in_use_is_kept():
    provider, http = gcp(
        {
            ("GET", "/instances/bioaf"): GCP_EPHEMERAL,
            ("GET", ADDRESSES): {"items": [{"name": "bioaf-ip", "address": "35.1.2.3", "status": "IN_USE"}]},
        }
    )
    assert provider.public_address() == "kept"
    assert not any(m == "POST" for m, _, _ in http.calls)


def test_gcp_an_ephemeral_address_is_reserved_in_place_then_reported_kept_once_in_use():
    # Promoting keeps the same address with no restart (what install-gcp.sh does for new installs).
    provider, http = gcp({("GET", "/instances/bioaf"): GCP_EPHEMERAL, ("GET", ADDRESSES): {}})
    assert provider.public_address() == "keeping"
    posts = [(u, b) for m, u, b in http.calls if m == "POST"]
    assert len(posts) == 1
    url, body = posts[0]
    assert url.endswith("/projects/app-p/regions/us-central1/addresses")
    assert body["address"] == "35.1.2.3" and body["addressType"] == "EXTERNAL"
    assert body["name"].startswith("bioaf-ip")
    reserving = {"items": [{"name": body["name"], "address": "35.1.2.3", "status": "RESERVING"}]}
    provider, http = gcp({("GET", "/instances/bioaf"): GCP_EPHEMERAL, ("GET", ADDRESSES): reserving})
    assert provider.public_address() == "keeping"
    assert not any(m == "POST" for m, _, _ in http.calls)


def test_aws_a_public_address_without_an_elastic_ip_would_change():
    provider, ec2 = aws()
    ec2.public_ip, ec2.elastic = "54.1.2.3", []
    assert provider.public_address() == "would_change"
    ec2.elastic = [{"PublicIp": "54.1.2.3", "InstanceId": "i-1"}]
    assert provider.public_address() == "kept"
    ec2.public_ip, ec2.elastic = None, []
    assert provider.public_address() == "kept"
