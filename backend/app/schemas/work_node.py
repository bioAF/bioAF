"""Pydantic schemas for work node API endpoints."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.entity_reference import ExperimentReference, ProjectSummary
from app.schemas.user_summary import UserSummary


class WorkNodeLaunchRequest(BaseModel):
    # Both scopes are optional, matching notebooks: a work node can be scoped to a
    # project, to a standalone experiment (which may have no project), or neither.
    # project_id is metadata on the session; experiment_id ties outputs to the
    # experiment in the same way notebook sessions do.
    project_id: int | None = None
    experiment_id: int | None = None
    environment_version_id: int
    machine_type: str
    input_file_ids: list[int] | None = None
    github_repo_ids: list[int] | None = None


class WorkNodeResponse(BaseModel):
    id: int
    session_type: str
    user: UserSummary | None = None
    project_id: int | None = None
    project: ProjectSummary | None = None
    # The Experiment the node was launched for; null for a Project-only or legacy unlinked node.
    experiment_id: int | None = None
    experiment: ExperimentReference | None = None
    environment_version_id: int | None = None
    machine_type: str | None = None
    input_file_ids: list[int] | None = None
    resource_profile: str
    cpu_cores: int
    memory_gb: int
    requested_disk_gb: int | None = None
    # The native machine this node was requested as (provider, native type, vCPUs, memory and unit, GPU),
    # recorded at launch; null for nodes launched before allocations were recorded.
    allocation: dict | None = None
    status: str
    # Set while status is "stop_failed": save_failed | delete_unconfirmed | state_unknown.
    stop_failure: str | None = None
    # The Work Node SSH policy this node was launched with, and what the node reported applying:
    # applied | failed (no range: password still allowed) | failed_closed (range unenforceable: key only).
    ssh_policy_revision: int | None = None
    ssh_policy_status: str | None = None
    failure_reason: str | None = None
    failure_message: str | None = None
    access_url: str | None = None
    gce_instance_name: str | None = None
    gce_zone: str | None = None
    github_repo_ids: list[int] | None = None
    # Last Heartbeat: the last successful report from the node (plan 03.5D), not the last attempt.
    heartbeat_at: datetime | None = None
    # How reporting stands: current | stale | unreachable | awaiting | unavailable; null unless running
    # (or kept running by a failed Stop). Never a reason to stop the node.
    report_status: str | None = None
    started_at: datetime | None = None
    stopped_at: datetime | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class WorkNodeListResponse(BaseModel):
    sessions: list[WorkNodeResponse]
    total: int


class MachineTypeResponse(BaseModel):
    name: str
    category: str
    cpu: int
    memory_gb: int
    # The unit ``memory_gb`` is in, as its provider states it ("GB" for GCE's documented sizes, "GiB" on EC2).
    memory_unit: str = "GB"
    gpu: str | None = None
    description: str
    # Whether this installation's provider can launch this choice, and why not. A choice whose native
    # machine would be smaller than advertised is unavailable rather than shrunk.
    available: bool = True
    unavailable_reason: str | None = None
    # The provider's own machine this choice launches (GCE machine type or EC2 instance type).
    native_type: str | None = None


class WorkNodeSettings(BaseModel):
    max_nodes_per_user: int = Field(default=2, ge=1, le=50)
    idle_timeout_hours: int = Field(default=24, ge=1, le=720)
    # Boot disk for the work-node VM. pd-ssd and pd-balanced both count toward
    # the regional SSD_TOTAL_GB quota; pd-standard uses the separate HDD quota.
    boot_disk_gb: int = Field(default=100, ge=20, le=1000)
    boot_disk_type: Literal["pd-ssd", "pd-balanced", "pd-standard"] = "pd-ssd"
