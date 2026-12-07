"""GCP provider adapter for the maintenance coordinator (dec-sec step 00).

Compute Engine REST, called as the dedicated maintenance service account (``http`` adds its token).
Recovery snapshots live in the separate recovery project, where neither the bioAF app identity nor the
bootstrap identity has any role; that project boundary is the snapshots' protection. Restore creates disks
from those snapshots in the application project and swaps them onto the stopped original VM with the
original device names and boot flag. Displaced disks are never deleted here.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable

from bioaf_maintenance.operation import Disk

API = "https://compute.googleapis.com/compute/v1"
Http = Callable[[str, str, dict | None], dict]


class HttpError(RuntimeError):
    """A Google API call answered with an error status."""

    def __init__(self, status: int, message: str = "") -> None:
        super().__init__(message or f"HTTP {status}")
        self.status = status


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

    def create_snapshot(self, disk: Disk, label: str) -> str:
        name = f"{label}-{disk.device}-{secrets.token_hex(3)}".lower()[:62].rstrip("-")
        body = {
            "name": name,
            "sourceDisk": f"projects/{self.app_project}/zones/{self.zone}/disks/{disk.id}",
            "labels": {"bioaf-recovery": self.installation_id.lower()[:63], "bioaf-boot": str(disk.boot).lower()},
            "description": f"bioAF recovery point ({label}), device {disk.device}",
        }
        self.http("POST", f"{API}/projects/{self.recovery_project}/global/snapshots", body)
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
        """Retention cleanup only (a separate identity in deployment); never during an operation."""
        self.http("DELETE", f"{API}/projects/{self.recovery_project}/global/snapshots/{snapshot_id}", None)

    def restore(self, point: dict) -> list[str]:
        displaced = []
        for entry in point.get("disks", []):
            new_name = f"{entry['disk']}-restored-{secrets.token_hex(3)}"[:62]
            self.http(
                "POST",
                f"{API}/projects/{self.app_project}/zones/{self.zone}/disks",
                {
                    "name": new_name,
                    "sourceSnapshot": f"projects/{self.recovery_project}/global/snapshots/{entry['snapshot']}",
                    "labels": {"bioaf-restored-from": point["id"].lower()[:63]},
                },
            )
            self.http("POST", f"{self._instance_url}/detachDisk?deviceName={entry['device']}", None)
            self.http(
                "POST",
                f"{self._instance_url}/attachDisk",
                {
                    "source": f"projects/{self.app_project}/zones/{self.zone}/disks/{new_name}",
                    "deviceName": entry["device"],
                    "boot": bool(entry.get("boot")),
                },
            )
            displaced.append(entry["disk"])
        return displaced
