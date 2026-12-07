"""Settings > Host Maintenance (dec-sec step 00)."""

from typing import Literal

from pydantic import BaseModel, ConfigDict


class HostStatusResponse(BaseModel):
    # current: a fresh report; stale: older than 12 hours; unknown: no usable report. Only current is
    # evidence of the host's state.
    state: Literal["current", "stale", "unknown"]
    report: dict | None
    age_seconds: int | None


class UpdatesOwnerRequest(BaseModel):
    """Who manages the host's automatic security-update configuration."""

    model_config = ConfigDict(extra="forbid")

    owner: Literal["bioaf", "organization"]


class HostRequestAccepted(BaseModel):
    requested: str


class EnrollmentCompleteRequest(BaseModel):
    """Public values the provider's approval returned (the portal addresses)."""

    model_config = ConfigDict(extra="forbid")

    provider: Literal["aws", "gcp"]
    portal_url: str
    admin_portal_url: str
