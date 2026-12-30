"""Which machine image a Work Node build produced, and which one a launch boots (step 11, stage 2).

One decision for both clouds. A build submission records its attempt and image name in the
version's ``vm_image``; the poller makes a version ready only when the provider reports exactly one
owned, private, available image under that name, and records its immutable ID. A launch boots that
recorded image, never the newest image that happens to share a name, and never a raw ID a client
supplied. Provider facts come from the Image Build BAL (``inspect_vm_image``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.platform.vm_image_policy import Verdict, VmImageFacts, judge

EVIDENCE_VERSION = 1
# Recorded (and committed) before the build is sent; the build's ID is not known yet.
SUBMITTING = "submitting"
SUBMITTED = "submitted"
VERIFIED = "verified"
REJECTED = "rejected"
# How many unreadable inspections of a successful build are tolerated before it is failed.
MAX_INSPECTIONS = 10


def _work_node_backend(cloud: str | None) -> str:
    """The Work Node backend of ``cloud``, from the one policy (``cloud_provider.POLICY``)."""
    from app.platform.cloud_provider import seam_backend

    return seam_backend(cloud, "work_node")


__all__ = [
    "Verdict",
    "VmImageFacts",
    "deployment_scope",
    "judge",
    "launch_image",
    "resolve_launch_image",
    "scope_mismatch",
    "vm_image_submission",
]


# How long a submission whose reply was lost may still produce its image: the build's own timeout (one
# hour) plus time for it to be queued. Past it, no build of this attempt can still finish.
SUBMISSION_WINDOW = timedelta(minutes=90)


def vm_image_submission(
    cloud: str, *, attempt_id: str, image_name: str, build_id: str | None, location: str, region: str
) -> dict:
    """The ``vm_image`` record of a build: ``submitting`` until its ID is known, then ``submitted``."""
    return {
        "version": EVIDENCE_VERSION,
        "provider": _work_node_backend(cloud),
        "state": SUBMITTED if build_id else SUBMITTING,
        "attempt_id": attempt_id,
        "image_name": image_name,
        "build_id": build_id,
        "location": location,
        "region": region,
        "submitted_at": datetime.now(timezone.utc).isoformat(),
    }


def verified_record(submission: dict, facts: VmImageFacts) -> dict:
    return {
        **submission,
        "state": VERIFIED,
        "image_id": facts.image_id,
        "verified_at": datetime.now(timezone.utc).isoformat(),
    }


def rejected_record(submission: dict, reason: str) -> dict:
    return {**submission, "state": REJECTED, "reason": reason, "image_id": None}


@dataclass(frozen=True)
class LaunchImage:
    """The image a launch boots: a recorded, verified build, or a legacy reference still to verify."""

    image_uri: str
    image_id: str | None
    image_name: str | None
    verified: bool

    def as_spec(self) -> dict:
        return {
            "image_uri": self.image_uri,
            "image_id": self.image_id,
            "image_name": self.image_name,
            "image_verified": self.verified,
        }


def deployment_scope(platform) -> dict:
    """The deployment an image build or launch runs in: provider, project or account, and region."""
    return {
        "provider": _work_node_backend(platform.cloud_provider),
        "location": platform.config.get("project_id") or platform.config.get("account_id") or "",
        "region": platform.config.get("region") or "",
    }


def scope_mismatch(record: dict | None, scope: dict | None) -> bool:
    """Whether an image record was reserved or built in another deployment than ``scope``: the one check
    for settlement, reconciliation and launch. A field the record does not carry (older records) is not
    compared."""
    if not record or not scope:
        return False
    return any(
        record.get(k) and scope.get(k) and str(record[k]) != str(scope[k]) for k in ("provider", "location", "region")
    )


def launch_image(version) -> LaunchImage:
    """The image a launch of ``version`` must boot.

    A verified build: its recorded ID and name. A version built before this record existed (or whose
    record is not verified): its ``image_uri`` as a legacy reference, which the adapter verifies as a
    unique owned build before sending, or refuses.
    """
    record = version.vm_image or {}
    if record.get("state") == VERIFIED and record.get("image_id"):
        return LaunchImage(
            image_uri=version.image_uri or "",
            image_id=str(record["image_id"]),
            image_name=record.get("image_name"),
            verified=True,
        )
    return LaunchImage(image_uri=version.image_uri or "", image_id=None, image_name=None, verified=False)


class ImageUnverifiable(Exception):
    """The image a launch would boot cannot be verified as the recorded or a unique owned build."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


async def resolve_launch_image(adapter, version, *, scope: dict | None = None) -> LaunchImage:
    """The verified image a launch of ``version`` boots, pinned by ID before anything is sent.

    A recorded build is read again by its name and must still be the recorded image. A legacy reference
    must resolve to exactly one owned, private, available image. Anything else raises ImageUnverifiable;
    the launch is refused and a rebuild is the recovery.
    """
    if scope_mismatch(version.vm_image, scope):
        raise ImageUnverifiable("deployment_changed")  # built for another deployment: never booted here
    reference = launch_image(version)
    found = await adapter.inspect_image(reference.as_spec())
    verdict = judge(found, expected_id=reference.image_id)
    if verdict.outcome != "verified" or verdict.facts is None:
        raise ImageUnverifiable(verdict.reason or "image_unverifiable")
    return LaunchImage(
        image_uri=reference.image_uri,
        image_id=verdict.facts.image_id,
        image_name=verdict.facts.name or reference.image_name,
        verified=True,
    )
