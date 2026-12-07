"""AWS provider adapter for the maintenance coordinator (dec-sec step 00).

EC2 through an injected client (boto3 in deployment), called as the dedicated maintenance execution role.
Recovery snapshots carry the ``bioaf:recovery`` tag, never ``bioaf:installation`` (whose resources the app
role may delete), and get a governance-mode EBS Snapshot Lock; unlocking is reserved to cloud
administrators. Restore creates volumes from the snapshots in the instance's Availability Zone with the
original type, performance and encryption key, and swaps them onto the stopped original instance with the
original device names. Displaced volumes are never deleted here.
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
        """Retention cleanup only, after the governance lock has expired (a separate cleanup role)."""
        self.ec2.delete_snapshot(SnapshotId=snapshot_id)

    def restore(self, point: dict) -> list[str]:
        zone = self._instance()["Placement"]["AvailabilityZone"]
        displaced = []
        for entry in point.get("disks", []):
            original = self.ec2.describe_volumes(VolumeIds=[entry["disk"]])["Volumes"][0]
            params: dict[str, Any] = {
                "SnapshotId": entry["snapshot"],
                "AvailabilityZone": zone,
                "VolumeType": original.get("VolumeType", "gp3"),
                "Encrypted": bool(original.get("Encrypted")),
                "TagSpecifications": [
                    {"ResourceType": "volume", "Tags": [{"Key": "bioaf:restored-from", "Value": point["id"]}]}
                ],
            }
            if original.get("KmsKeyId"):
                params["KmsKeyId"] = original["KmsKeyId"]
            for key in ("Iops", "Throughput"):
                if original.get(key):
                    params[key] = original[key]
            new_volume = self.ec2.create_volume(**params)["VolumeId"]
            self.ec2.get_waiter("volume_available").wait(VolumeIds=[new_volume])
            self.ec2.detach_volume(VolumeId=entry["disk"], InstanceId=self.instance_id)
            self.ec2.get_waiter("volume_available").wait(VolumeIds=[entry["disk"]])
            self.ec2.attach_volume(VolumeId=new_volume, InstanceId=self.instance_id, Device=entry["device"])
            displaced.append(entry["disk"])
        return displaced
