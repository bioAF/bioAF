"""Read-only provider checks behind independent Work Node host verification (step 11, stage 5.3).

The provider half of ``app.services.work_node_host_verification``: what the current instance and the
provider's record of its original creation say, compared with a trusted binding. No effects.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.platform.ssh_fingerprint import key_fingerprint


@dataclass(frozen=True)
class Verification:
    verified: bool
    reason: str = ""
    fingerprint: str | None = None
    address: str | None = None
    instance_id: str | None = None


def _refuse(reason: str) -> Verification:
    return Verification(False, reason=reason)


# The creation record and the instance must describe the same moment: a VM made later under the same
# identity is not the one the record proves.
CREATION_SKEW = timedelta(minutes=10)
# CloudTrail answers at most 50 events a page; a history longer than this is not read in part.
MAX_TRAIL_PAGES = 20


def _time(value) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _same_moment(a, b) -> bool:
    first, second = _time(a), _time(b)
    return first is not None and second is not None and abs(first - second) <= CREATION_SKEW


def clients(provider: str, region: str | None = None):
    """The read-only clients the operator tool uses with the operator's own cloud credentials."""
    if provider == "ec2":
        import boto3

        return boto3.client("ec2", region_name=region), boto3.client("cloudtrail", region_name=region)
    from google.cloud import compute_v1

    return compute_v1.InstancesClient(), compute_v1.ZoneOperationsClient()


# -- EC2 ---------------------------------------------------------------------------------------------


def _trail_events(trail, instance_id: str) -> list | str:
    events: list = []
    token = None
    for _ in range(MAX_TRAIL_PAGES):
        kwargs = {
            "LookupAttributes": [{"AttributeKey": "ResourceName", "AttributeValue": instance_id}],
            "MaxResults": 50,
        }
        if token:
            kwargs["NextToken"] = token
        answer = trail.lookup_events(**kwargs)
        events.extend(answer.get("Events", []))
        token = answer.get("NextToken")
        if not token:
            return events
    return "creation history is too long to read completely"


def _ec2_creation(trail, instance_id: str, *, launcher: str) -> dict | str:
    """The one successful RunInstances call that made ``instance_id``, made by ``launcher`` (the backend's
    role ARN): its tags and time. Otherwise a refusal reason. Every page of the history is read."""
    try:
        events = _trail_events(trail, instance_id)
    except Exception:
        return "creation history unreadable (denied or unavailable)"
    if isinstance(events, str):
        return events
    found = []
    for event in events:
        if event.get("EventName") != "RunInstances":
            continue
        try:
            detail = json.loads(event.get("CloudTrailEvent") or "{}")
        except ValueError:
            return "creation history unreadable"
        if detail.get("errorCode"):
            continue
        made = [
            i.get("instanceId")
            for i in ((detail.get("responseElements") or {}).get("instancesSet") or {}).get("items", [])
        ]
        if instance_id not in made:
            continue
        tags: dict = {}
        for spec in ((detail.get("requestParameters") or {}).get("tagSpecificationSet") or {}).get("items", []):
            if spec.get("resourceType") == "instance":
                tags.update({t.get("key"): t.get("value") for t in spec.get("tags", [])})
        identity = detail.get("userIdentity") or {}
        issuer = ((identity.get("sessionContext") or {}).get("sessionIssuer") or {}).get("arn")
        found.append({"tags": tags, "by": issuer or identity.get("arn"), "at": detail.get("eventTime")})
    if not found:
        return "no successful creation is recorded (history missing, expired or denied)"
    if len(found) > 1:
        return "creation history is ambiguous"
    (creation,) = found
    if not launcher or creation["by"] != launcher:
        return "the original creation was not made by this installation's backend"
    return creation


def verify_ec2(
    ec2,
    trail,
    *,
    instance_id: str,
    installation: str,
    binding: dict | None,
    session_id: int | None = None,
    user_id: int | None = None,
    launcher: str | None = None,
) -> Verification:
    """Verify an EC2 Work Node against its binding (database readable) or its creation event (database down).

    With the database down, ``launcher`` (the installation backend's role ARN) must have made the instance,
    and the creation event's time must be the instance's own creation (its primary interface's attachment).
    """
    created_at = None
    if binding is not None:
        # The recorded binding must be complete and agree with itself: its immutable ID (an EC2 instance's
        # name is that ID) and its launch attempt are all required, and all must name this instance.
        if not all(
            binding.get(k) for k in ("provider_instance_id", "launch_attempt_id", "instance_name", "location", "zone")
        ):
            return _refuse("identity: the recorded binding is incomplete")
        if binding["provider_instance_id"] != instance_id or binding["instance_name"] != instance_id:
            return _refuse("identity: the recorded instance ID differs")
        # The recorded deployment must be the installation asked about: its account (the binding's location).
        account = str(installation or "").split("-", 1)[0]  # "<12-digit account>-<region>"
        if not account or str(binding["location"]) != account:
            return _refuse("identity: the recorded deployment is another account's")
        expected = {
            "bioaf-session": str(binding["session_id"]),
            "bioaf-user": str(binding["user_id"]),
            "bioaf-launch": binding.get("launch_attempt_id") or "",
        }
        fingerprint = key_fingerprint(binding.get("host_public_key"))
        if not fingerprint:
            return _refuse("fingerprint: no host key is recorded for this node")
    else:
        if session_id is None or user_id is None:
            return _refuse("identity: the session and owner are required")
        creation = _ec2_creation(trail, instance_id, launcher=launcher or "")
        if isinstance(creation, str):
            return _refuse(f"identity: {creation}")
        created, created_at = creation["tags"], creation["at"]
        expected = {
            "bioaf-session": str(session_id),
            "bioaf-user": str(user_id),
            "bioaf-launch": created.get("bioaf-launch") or "",
        }
        if created.get("bioaf:installation") != installation:
            return _refuse("identity: the original creation was for another installation")
        if (
            created.get("bioaf-session") != expected["bioaf-session"]
            or created.get("bioaf-user") != expected["bioaf-user"]
            or not expected["bioaf-launch"]
        ):
            return _refuse("identity: the original creation was for another session, owner or launch")
        fingerprint = created.get("bioaf-host-key-sha256")
        if not fingerprint:
            return _refuse("fingerprint: the original creation published no host key fingerprint")
    try:
        reservations = ec2.describe_instances(InstanceIds=[instance_id]).get("Reservations", [])
        (instance,) = [i for r in reservations for i in r.get("Instances", [])]
        (owner,) = {r.get("OwnerId") for r in reservations}
    except Exception:
        return _refuse("identity: the instance cannot be read")
    if not owner or str(owner) != str(installation or "").split("-", 1)[0]:
        return _refuse("identity: the instance's account is not this installation's")
    if instance.get("InstanceId") != instance_id:
        return _refuse("identity: another instance answered")
    placed = (instance.get("Placement") or {}).get("AvailabilityZone")
    if binding is not None and placed != binding["zone"]:
        return _refuse("identity: the instance is not in its recorded zone")
    if binding is None:
        primary = next(
            (n for n in instance.get("NetworkInterfaces") or [] if (n.get("Attachment") or {}).get("DeviceIndex") == 0),
            None,
        )
        if primary is None or not _same_moment((primary.get("Attachment") or {}).get("AttachTime"), created_at):
            return _refuse("identity: the instance was not made by the recorded creation")
    tags = {t["Key"]: t["Value"] for t in instance.get("Tags", [])}
    if tags.get("bioaf:installation") != installation:
        return _refuse("identity: the instance is not this installation's")
    if any(tags.get(k) != v for k, v in expected.items()):
        return _refuse("identity: the instance's session, owner or launch differs")
    if tags.get("bioaf-host-key-sha256") != fingerprint:
        return _refuse("fingerprint: the published fingerprint is missing or differs")
    return Verification(True, fingerprint=fingerprint, address=instance.get("PublicIpAddress"), instance_id=instance_id)


# -- GCE ---------------------------------------------------------------------------------------------


def _gce_creation(operations, *, project: str, zone: str, name: str, launcher: str) -> dict | str:
    """The one successful insert of ``name``, made by ``launcher`` (the backend's service account): the ID it
    created and when. Otherwise a refusal reason."""
    from google.cloud import compute_v1

    target = f"https://www.googleapis.com/compute/v1/projects/{project}/zones/{zone}/instances/{name}"
    try:
        found = list(
            operations.list(
                request=compute_v1.ListZoneOperationsRequest(
                    project=project, zone=zone, filter=f'(operationType = "insert") AND (targetLink = "{target}")'
                )
            )
        )
    except Exception:
        return "creation history unreadable (denied or unavailable)"
    done = [
        op
        for op in found
        if str(getattr(op.status, "name", op.status)) == "DONE" and not op.error and str(op.target_link) == target
    ]
    if not done:
        return "no successful creation is recorded (history missing, expired or denied)"
    if len(done) > 1:
        return "creation history is ambiguous"
    (op,) = done
    if not launcher or str(op.user or "") != launcher:
        return "the original creation was not made by this installation's backend"
    return {"id": int(op.target_id), "at": op.insert_time}


def verify_gce(
    instances,
    operations,
    *,
    project: str,
    zone: str,
    name: str,
    binding: dict | None,
    session_id: int | None = None,
    user_id: int | None = None,
    launcher: str | None = None,
) -> Verification:
    """Verify a GCE Work Node against its binding (database readable) or its insert operation (database down).

    With the database down, ``launcher`` (the installation backend's service account) must have made the
    VM, at the VM's own creation time, for this session and owner.
    """
    created_at = None
    if binding is not None:
        expected_id = str(binding.get("provider_instance_id") or "")
        expected_session = str(binding["session_id"])
        expected_owner = str(binding["user_id"])
        recorded_key = binding.get("host_public_key")
        if (
            not expected_id
            or not recorded_key
            or not all(binding.get(k) for k in ("launch_attempt_id", "instance_name", "location", "zone"))
        ):
            return _refuse("identity: the binding has no immutable ID, name, launch, deployment or host key")
        if binding["instance_name"] != name:
            return _refuse("identity: the recorded VM name differs")
        # The deployment asked about must be the recorded one: its project and zone.
        if binding["location"] != project or binding["zone"] != zone:
            return _refuse("identity: the recorded project or zone differs")
    else:
        if session_id is None or user_id is None:
            return _refuse("identity: the session and owner are required")
        created = _gce_creation(operations, project=project, zone=zone, name=name, launcher=launcher or "")
        if isinstance(created, str):
            return _refuse(f"identity: {created}")
        expected_id, expected_session, recorded_key = str(created["id"]), str(session_id), None
        expected_owner, created_at = str(user_id), created["at"]
    try:
        instance = instances.get(project=project, zone=zone, instance=name)
    except Exception:
        return _refuse("identity: the instance cannot be read")
    if str(instance.id) != expected_id:
        return _refuse("identity: the VM under this name is not the one created")
    labels = dict(instance.labels or {})
    if labels.get("bioaf-session") != expected_session or labels.get("bioaf-managed") != "true":
        return _refuse("identity: the VM's session differs")
    if labels.get("bioaf-user") != expected_owner:
        return _refuse("identity: the VM's owner differs")
    if binding is None and (
        not labels.get("bioaf-launch") or not _same_moment(instance.creation_timestamp, created_at)
    ):
        return _refuse("identity: the VM was not made by the recorded creation")
    if binding is not None and labels.get("bioaf-launch") != binding["launch_attempt_id"]:
        return _refuse("identity: the VM's launch differs")
    published = next((i.value for i in instance.metadata.items if i.key == "bioaf-host-public-key"), None)
    fingerprint = key_fingerprint(published)
    if not fingerprint:
        return _refuse("fingerprint: the VM publishes no host key")
    if recorded_key is not None and key_fingerprint(recorded_key) != fingerprint:
        return _refuse("fingerprint: the published host key differs from the recorded one")
    address = None
    for iface in instance.network_interfaces:
        for access in iface.access_configs:
            address = address or access.nat_i_p or None
    return Verification(True, fingerprint=fingerprint, address=address, instance_id=str(instance.id))
