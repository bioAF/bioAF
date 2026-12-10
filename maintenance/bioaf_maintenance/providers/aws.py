"""AWS provider adapter for the maintenance coordinator (dec-sec step 00).

EC2 through an injected client (boto3 in deployment), called as the dedicated maintenance execution role.
Recovery snapshots carry the ``bioaf:recovery`` tag, never ``bioaf:installation`` (whose resources the app
role may delete), and get a governance-mode EBS Snapshot Lock; unlocking is reserved to cloud
administrators. Restore creates volumes from the snapshots in the instance's Availability Zone with the
original type, performance and encryption key, and swaps them onto the stopped original instance with the
original device names, one idempotent step at a time. Displaced volumes are never deleted here.
"""

from __future__ import annotations

from typing import Any

from bioaf_maintenance.operation import Disk

LOCK_DAYS = 30


class AwsProvider:
    def __init__(self, *, ec2: Any, instance_id: str, installation_id: str):
        self.ec2 = ec2
        self.instance_id = instance_id
        self.installation_id = installation_id

    def _instance(self) -> dict:
        return self.ec2.describe_instances(InstanceIds=[self.instance_id])["Reservations"][0]["Instances"][0]

    def instance_state(self) -> str:
        return self._instance()["State"]["Name"]

    def public_address(self) -> str:
        """Whether the VM's public address survives a stop. Only an Elastic IP does; an automatic public address
        is released by the stop and cannot be kept, so the operation refuses before anything changes."""
        if not self._instance().get("PublicIpAddress"):
            return "kept"
        found = self.ec2.describe_addresses(Filters=[{"Name": "instance-id", "Values": [self.instance_id]}])
        return "kept" if found.get("Addresses") else "would_change"

    def stop_instance(self) -> None:
        self.ec2.stop_instances(InstanceIds=[self.instance_id])

    def start_instance(self) -> None:
        self.ec2.start_instances(InstanceIds=[self.instance_id])

    def disks(self) -> list[Disk]:
        instance = self._instance()
        root = instance.get("RootDeviceName")
        return [
            Disk(id=m["Ebs"]["VolumeId"], device=m["DeviceName"], boot=m["DeviceName"] == root)
            for m in instance.get("BlockDeviceMappings", [])
            if "Ebs" in m
        ]

    def create_snapshot(self, disk: Disk, label: str) -> str:
        # EC2 has no idempotency token for snapshots: a snapshot already made for this label and device (an
        # earlier request whose answer was lost) is found by its tags and used instead of a second one.
        existing = self.ec2.describe_snapshots(
            OwnerIds=["self"],
            Filters=[
                {"Name": "tag:bioaf:recovery-point", "Values": [label]},
                {"Name": "tag:bioaf:device", "Values": [disk.device]},
            ],
        ).get("Snapshots", [])
        usable = [s for s in existing if s.get("State") not in ("error", "recoverable")]
        if usable:
            return usable[0]["SnapshotId"]
        answer = self.ec2.create_snapshot(
            VolumeId=disk.id,
            Description=f"bioAF recovery point ({label}), device {disk.device}",
            TagSpecifications=[
                {
                    "ResourceType": "snapshot",
                    "Tags": [
                        {"Key": "bioaf:recovery", "Value": self.installation_id},
                        {"Key": "bioaf:recovery-point", "Value": label},
                        {"Key": "bioaf:device", "Value": disk.device},
                    ],
                }
            ],
        )
        return answer["SnapshotId"]

    def snapshot_state(self, snapshot_id: str) -> str:
        snapshots = self.ec2.describe_snapshots(SnapshotIds=[snapshot_id])["Snapshots"]
        state = snapshots[0]["State"] if snapshots else "error"
        return {"completed": "ready", "error": "failed", "recoverable": "failed"}.get(state, "pending")

    def protect_snapshot(self, snapshot_id: str) -> None:
        self.ec2.lock_snapshot(SnapshotId=snapshot_id, LockMode="governance", LockDuration=LOCK_DAYS)

    def snapshot_protected(self, snapshot_id: str) -> bool:
        locked = self.ec2.describe_locked_snapshots(SnapshotIds=[snapshot_id]).get("Snapshots", [])
        return bool(locked) and locked[0].get("LockState") in ("governance", "compliance", "compliance-cooloff")

    def delete_snapshot(self, snapshot_id: str) -> None:
        """Retention cleanup only, after the governance lock has expired (a separate cleanup role). A snapshot
        that is already gone counts as deleted."""
        try:
            self.ec2.delete_snapshot(SnapshotId=snapshot_id)
        except Exception as exc:  # noqa: BLE001
            response = getattr(exc, "response", None)
            code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
            if code != "InvalidSnapshot.NotFound":
                raise

    # -- Restore, one idempotent step at a time ---------------------------------------------------------

    def create_restored_disk(self, entry: dict, point_id: str) -> str:
        name = entry["name"]
        found = self.ec2.describe_volumes(Filters=[{"Name": "tag:bioaf:restore-name", "Values": [name]}])["Volumes"]
        usable = [v for v in found if v.get("State") not in ("deleting", "deleted", "error")]
        if usable:
            return usable[0]["VolumeId"]
        zone = self._instance()["Placement"]["AvailabilityZone"]
        original = self.ec2.describe_volumes(VolumeIds=[entry["original"]])["Volumes"][0]
        params: dict[str, Any] = {
            "SnapshotId": entry["snapshot"],
            "AvailabilityZone": zone,
            "VolumeType": original.get("VolumeType", "gp3"),
            "Encrypted": bool(original.get("Encrypted")),
            "ClientToken": name[:64],  # a repeated request returns the same volume
            "TagSpecifications": [
                {
                    "ResourceType": "volume",
                    "Tags": [
                        {"Key": "bioaf:restored-from", "Value": point_id},
                        {"Key": "bioaf:restore-name", "Value": name},
                    ],
                }
            ],
        }
        if original.get("KmsKeyId"):
            params["KmsKeyId"] = original["KmsKeyId"]
        for key in ("Iops", "Throughput"):
            if original.get(key):
                params[key] = original[key]
        return self.ec2.create_volume(**params)["VolumeId"]

    def disk_ready(self, disk_id: str) -> bool:
        return self.ec2.describe_volumes(VolumeIds=[disk_id])["Volumes"][0].get("State") in ("available", "in-use")

    def _mapping(self, device: str) -> dict | None:
        for m in self._instance().get("BlockDeviceMappings", []):
            if m.get("DeviceName") == device and "Ebs" in m:
                return m["Ebs"]
        return None

    def attached_disk(self, device: str) -> str | None:
        mapping = self._mapping(device)
        return mapping["VolumeId"] if mapping else None

    def detach_disk(self, device: str) -> None:
        mapping = self._mapping(device)
        if mapping and mapping.get("Status", "attached") in ("attached", "attaching"):
            self.ec2.detach_volume(VolumeId=mapping["VolumeId"], InstanceId=self.instance_id)

    def attach_disk(self, disk_id: str, device: str, boot: bool) -> None:
        if self.attached_disk(device) == disk_id:
            return
        self.ec2.attach_volume(VolumeId=disk_id, InstanceId=self.instance_id, Device=device)
