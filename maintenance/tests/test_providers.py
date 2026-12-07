"""Provider adapters for the maintenance coordinator (dec-sec step 00).

GCP: Compute Engine REST, authenticated as the maintenance service account. Snapshots live in the separate
recovery project; restore creates disks from them in the application project and swaps them onto the
stopped original VM with the same device names and boot flag, keeping the displaced disks.
AWS: EC2 through an injected client (boto3 in deployment). Snapshots carry the recovery ownership tag
(never the installation tag the app may delete) and a governance-mode Snapshot Lock; restore swaps
volumes on the stopped original instance with the original device names, type and encryption key.
"""

from __future__ import annotations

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


def test_gcp_snapshots_are_created_in_the_recovery_project_with_recovery_labels():
    provider, http = gcp()
    sid = provider.create_snapshot(Disk("bioaf", "persistent-disk-0", True), "bioaf-recovery-op-1-24.04")
    method, url, body = http.calls[-1]
    assert method == "POST"
    assert url == "https://compute.googleapis.com/compute/v1/projects/rec-p/global/snapshots"
    assert body["sourceDisk"] == "projects/app-p/zones/us-central1-a/disks/bioaf"
    assert body["labels"]["bioaf-recovery"] == "inst-1"
    assert "bioaf-installation" not in body["labels"]
    assert sid == body["name"]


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


def test_gcp_restore_swaps_disks_on_the_stopped_vm_keeping_device_names_and_the_old_disks():
    provider, http = gcp()
    point = {
        "id": "rp-1",
        "disks": [
            {"disk": "bioaf", "device": "persistent-disk-0", "boot": True, "snapshot": "s-boot"},
            {"disk": "bioaf-data", "device": "data", "boot": False, "snapshot": "s-data"},
        ],
    }
    displaced = provider.restore(point)
    assert displaced == ["bioaf", "bioaf-data"]
    creates = [c for c in http.calls if c[0] == "POST" and c[1].endswith("/disks")]
    assert [c[2]["sourceSnapshot"] for c in creates] == [
        "projects/rec-p/global/snapshots/s-boot",
        "projects/rec-p/global/snapshots/s-data",
    ]
    detaches = [c for c in http.calls if "detachDisk" in c[1]]
    attaches = [c for c in http.calls if "attachDisk" in c[1]]
    assert [d[1].split("deviceName=")[1] for d in detaches] == ["persistent-disk-0", "data"]
    assert [a[2]["deviceName"] for a in attaches] == ["persistent-disk-0", "data"]
    assert [a[2]["boot"] for a in attaches] == [True, False]
    assert not any(c[0] == "DELETE" for c in http.calls)


# -- AWS ---------------------------------------------------------------------------------------------


class FakeEc2:
    def __init__(self):
        self.calls = []
        self.state = "running"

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
                            "Placement": {"AvailabilityZone": "us-east-1a"},
                            "RootDeviceName": "/dev/sda1",
                            "BlockDeviceMappings": [
                                {"DeviceName": "/dev/sda1", "Ebs": {"VolumeId": "vol-root"}},
                                {"DeviceName": "/dev/sdf", "Ebs": {"VolumeId": "vol-data"}},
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

    def create_snapshot(self, **kw):
        self._rec("create_snapshot", **kw)
        return {"SnapshotId": f"snap-{kw['VolumeId']}"}

    def describe_snapshots(self, **kw):
        self._rec("describe_snapshots", **kw)
        return {"Snapshots": [{"State": "completed", "VolumeId": "vol-root"}]}

    def lock_snapshot(self, **kw):
        self._rec("lock_snapshot", **kw)

    def describe_locked_snapshots(self, **kw):
        self._rec("describe_locked_snapshots", **kw)
        return {"Snapshots": [{"LockState": "governance"}]}

    def describe_volumes(self, **kw):
        self._rec("describe_volumes", **kw)
        return {
            "Volumes": [
                {"VolumeType": "gp3", "Encrypted": True, "KmsKeyId": "arn:kms:key/1", "Iops": 3000, "Throughput": 125}
            ]
        }

    def create_volume(self, **kw):
        self._rec("create_volume", **kw)
        return {"VolumeId": f"vol-new-{kw['SnapshotId']}"}

    def detach_volume(self, **kw):
        self._rec("detach_volume", **kw)

    def attach_volume(self, **kw):
        self._rec("attach_volume", **kw)

    def get_waiter(self, name):
        class W:
            def wait(self, **kw):
                pass

        return W()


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


def test_aws_restore_swaps_volumes_on_the_stopped_instance_with_the_same_devices_and_encryption():
    provider, ec2 = aws()
    point = {
        "id": "rp-1",
        "disks": [
            {"disk": "vol-root", "device": "/dev/sda1", "boot": True, "snapshot": "snap-root"},
            {"disk": "vol-data", "device": "/dev/sdf", "boot": False, "snapshot": "snap-data"},
        ],
    }
    displaced = provider.restore(point)
    assert displaced == ["vol-root", "vol-data"]
    creates = [kw for n, kw in ec2.calls if n == "create_volume"]
    assert [c["SnapshotId"] for c in creates] == ["snap-root", "snap-data"]
    assert all(
        c["AvailabilityZone"] == "us-east-1a" and c["Encrypted"] and c["KmsKeyId"] == "arn:kms:key/1" for c in creates
    )
    attaches = [kw for n, kw in ec2.calls if n == "attach_volume"]
    assert [(a["VolumeId"], a["Device"]) for a in attaches] == [
        ("vol-new-snap-root", "/dev/sda1"),
        ("vol-new-snap-data", "/dev/sdf"),
    ]
    assert not any(n.startswith("delete") for n, _ in ec2.calls)
