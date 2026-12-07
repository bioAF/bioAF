"""GCP provider adapter for the maintenance coordinator (dec-sec step 00).

Compute Engine REST, called as the dedicated maintenance service account (``http`` adds its token).
Recovery snapshots live in the separate recovery project, where neither the bioAF app identity nor the
bootstrap identity has any role; that project boundary is the snapshots' protection. Restore creates disks
from those snapshots in the application project and swaps them onto the stopped original VM with the
original device names and boot flag, one idempotent step at a time. Displaced disks are never deleted here.
"""

from __future__ import annotations

import hashlib
import re
import urllib.parse
from collections.abc import Callable

from bioaf_maintenance.operation import Disk

API = "https://compute.googleapis.com/compute/v1"
Http = Callable[[str, str, dict | None], dict]


class HttpError(RuntimeError):
    """A Google API call answered with an error status."""

    def __init__(self, status: int, message: str = "") -> None:
        super().__init__(message or f"HTTP {status}")
        self.status = status


def resource_name(*parts: str) -> str:
    """A Compute Engine resource name for these parts: lowercase letters, digits and hyphens, starting with a
    letter, at most 63 characters. Stable for the same parts (so a repeated request finds the first resource),
    and distinct for different parts even when they are shortened (a digest of the original is appended)."""
    raw = "-".join(parts)
    cleaned = re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "-", raw.lower())).strip("-")
    if not cleaned[:1].isalpha():
        cleaned = f"b-{cleaned}".rstrip("-")
    return f"{cleaned[:54].rstrip('-')}-{hashlib.sha256(raw.encode()).hexdigest()[:8]}"


def label_value(value: str) -> str:
    """A Compute Engine label value: lowercase letters, digits, underscores and hyphens, at most 63."""
    return re.sub(r"[^a-z0-9_-]", "-", value.lower())[:63]


class GcpProvider:
    def __init__(
        self, *, http: Http, app_project: str, zone: str, instance: str, recovery_project: str, installation_id: str
    ):
        self.http = http
        self.app_project = app_project
        self.zone = zone
        self.instance = instance
        self.recovery_project = recovery_project
        self.installation_id = installation_id

    @property
    def _instance_url(self) -> str:
        return f"{API}/projects/{self.app_project}/zones/{self.zone}/instances/{self.instance}"

    def _instance(self) -> dict:
        return self.http("GET", self._instance_url, None)

    def instance_state(self) -> str:
        return self._instance().get("status", "UNKNOWN")

    def public_address(self) -> str:
        """Whether the VM's public address survives a stop. An ephemeral address is released by a stop, so it is
        reserved in place first: the same address, no restart (as install-gcp.sh does for new installs)."""
        ips = [
            ac["natIP"]
            for ni in self._instance().get("networkInterfaces", [])
            for ac in ni.get("accessConfigs", [])
            if ac.get("natIP")
        ]
        region = self.zone.rsplit("-", 1)[0]
        collection = f"{API}/projects/{self.app_project}/regions/{region}/addresses"
        state = "kept"
        for ip in ips:
            query = urllib.parse.quote(f'address="{ip}"')
            found = [
                a
                for a in self.http("GET", f"{collection}?filter={query}", None).get("items", [])
                if a.get("address") == ip
            ]
            if any(a.get("status") == "IN_USE" for a in found):
                continue
            if not found:
                self._create(
                    collection,
                    {"name": resource_name("bioaf-ip", self.installation_id), "address": ip, "addressType": "EXTERNAL"},
                )
            state = "keeping"
        return state

    def stop_instance(self) -> None:
        self.http("POST", self._instance_url + "/stop", None)

    def start_instance(self) -> None:
        self.http("POST", self._instance_url + "/start", None)

    def disks(self) -> list[Disk]:
        out = []
        for d in self._instance().get("disks", []):
            source = d.get("source", "")
            out.append(Disk(id=source.rsplit("/", 1)[-1], device=d.get("deviceName", ""), boot=bool(d.get("boot"))))
        return out

    def _exists(self, url: str) -> bool:
        try:
            self.http("GET", url, None)
        except HttpError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    def _create(self, collection: str, body: dict) -> None:
        try:
            self.http("POST", collection, body)
        except HttpError as exc:
            if exc.status != 409:  # 409: an earlier, interrupted request already created it
                raise

    def create_snapshot(self, disk: Disk, label: str) -> str:
        name = resource_name("bioaf-rp", label, disk.device)
        collection = f"{API}/projects/{self.recovery_project}/global/snapshots"
        if self._exists(f"{collection}/{name}"):
            return name
        body = {
            "name": name,
            "sourceDisk": f"projects/{self.app_project}/zones/{self.zone}/disks/{disk.id}",
            "labels": {"bioaf-recovery": label_value(self.installation_id), "bioaf-boot": str(disk.boot).lower()},
            "description": f"bioAF recovery point ({label}), device {disk.device}",
        }
        self._create(collection, body)
        return name

    def snapshot_state(self, snapshot_id: str) -> str:
        status = self.http("GET", f"{API}/projects/{self.recovery_project}/global/snapshots/{snapshot_id}", None).get(
            "status"
        )
        return {"READY": "ready", "FAILED": "failed"}.get(status or "", "pending")

    def protect_snapshot(self, snapshot_id: str) -> None:
        # Protection is where the snapshot lives: the recovery project the app and bootstrap cannot reach.
        return None

    def snapshot_protected(self, snapshot_id: str) -> bool:
        record = self.http("GET", f"{API}/projects/{self.recovery_project}/global/snapshots/{snapshot_id}", None)
        return f"projects/{self.recovery_project}/global/snapshots/" in record.get("selfLink", "")

    def delete_snapshot(self, snapshot_id: str) -> None:
        """Retention cleanup only (a separate identity in deployment); never during an operation. A snapshot
        that is already gone counts as deleted."""
        try:
            self.http("DELETE", f"{API}/projects/{self.recovery_project}/global/snapshots/{snapshot_id}", None)
        except HttpError as exc:
            if exc.status != 404:
                raise

    # -- Restore, one idempotent step at a time ---------------------------------------------------------

    @property
    def _disks_url(self) -> str:
        return f"{API}/projects/{self.app_project}/zones/{self.zone}/disks"

    def create_restored_disk(self, entry: dict, point_id: str) -> str:
        name = resource_name(entry["name"])
        if self._exists(f"{self._disks_url}/{name}"):
            return name
        body = {
            "name": name,
            "sourceSnapshot": f"projects/{self.recovery_project}/global/snapshots/{entry['snapshot']}",
            "labels": {"bioaf-restored-from": label_value(point_id)},
        }
        original = self.http("GET", f"{self._disks_url}/{entry['original']}", None)
        if original.get("type"):
            body["type"] = original["type"]  # the same disk type as the disk it replaces
        self._create(self._disks_url, body)
        return name

    def disk_ready(self, disk_id: str) -> bool:
        return self.http("GET", f"{self._disks_url}/{disk_id}", None).get("status") == "READY"

    def attached_disk(self, device: str) -> str | None:
        for d in self._instance().get("disks", []):
            if d.get("deviceName") == device:
                return d.get("source", "").rsplit("/", 1)[-1] or None
        return None

    def detach_disk(self, device: str) -> None:
        if self.attached_disk(device) is not None:
            self.http("POST", f"{self._instance_url}/detachDisk?deviceName={device}", None)

    def attach_disk(self, disk_id: str, device: str, boot: bool) -> None:
        if self.attached_disk(device) == disk_id:
            return
        self.http(
            "POST",
            f"{self._instance_url}/attachDisk",
            {
                "source": f"projects/{self.app_project}/zones/{self.zone}/disks/{disk_id}",
                "deviceName": device,
                "boot": boot,
            },
        )
