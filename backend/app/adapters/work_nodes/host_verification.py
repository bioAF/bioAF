"""Read-only provider checks behind independent Work Node host verification (step 11, stage 5.3).

The provider half of ``app.services.work_node_host_verification``: what the current instance and the
provider's record of its original creation say, compared with a trusted binding. No effects.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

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


def clients(provider: str, region: str | None = None):
    """The read-only clients the operator tool uses with the operator's own cloud credentials."""
    if provider == "ec2":
        import boto3

        return boto3.client("ec2", region_name=region), boto3.client("cloudtrail", region_name=region)
    from google.cloud import compute_v1

    return compute_v1.InstancesClient(), compute_v1.ZoneOperationsClient()


# -- EC2 ---------------------------------------------------------------------------------------------


def _ec2_creation(trail, instance_id: str) -> dict | None | str:
    """The tags the one successful RunInstances call that made ``instance_id`` set, or a refusal reason."""
    try:
        events = trail.lookup_events(
            LookupAttributes=[{"AttributeKey": "ResourceName", "AttributeValue": instance_id}], MaxResults=50
        ).get("Events", [])
    except Exception:
        return "creation history unreadable (denied or unavailable)"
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
        found.append(tags)
    if not found:
        return "no successful creation is recorded (history missing, expired or denied)"
    if len(found) > 1:
        return "creation history is ambiguous"
    return found[0]


def verify_ec2(
    ec2,
    trail,
    *,
    instance_id: str,
    installation: str,
    binding: dict | None,
    session_id: int | None = None,
    user_id: int | None = None,
) -> Verification:
    """Verify an EC2 Work Node against its binding (database readable) or its creation event (database down)."""
    if binding is not None:
        if binding.get("provider_instance_id") and binding["provider_instance_id"] != instance_id:
            return _refuse("identity: the recorded instance ID differs")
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
        created = _ec2_creation(trail, instance_id)
        if isinstance(created, str) or created is None:
            return _refuse(f"identity: {created}")
        expected = {
            "bioaf-session": str(session_id),
            "bioaf-user": str(user_id),
            "bioaf-launch": created.get("bioaf-launch") or "",
        }
        if (
            created.get("bioaf-session") != expected["bioaf-session"]
            or created.get("bioaf-user") != expected["bioaf-user"]
        ):
            return _refuse("identity: the original creation was for another session or owner")
        fingerprint = created.get("bioaf-host-key-sha256")
        if not fingerprint:
            return _refuse("fingerprint: the original creation published no host key fingerprint")
    try:
        reservations = ec2.describe_instances(InstanceIds=[instance_id]).get("Reservations", [])
        (instance,) = [i for r in reservations for i in r.get("Instances", [])]
    except Exception:
        return _refuse("identity: the instance cannot be read")
    if instance.get("InstanceId") != instance_id:
        return _refuse("identity: another instance answered")
    tags = {t["Key"]: t["Value"] for t in instance.get("Tags", [])}
    if tags.get("bioaf:installation") != installation:
        return _refuse("identity: the instance is not this installation's")
    if any(tags.get(k) != v for k, v in expected.items()):
        return _refuse("identity: the instance's session, owner or launch differs")
    if tags.get("bioaf-host-key-sha256") != fingerprint:
        return _refuse("fingerprint: the published fingerprint is missing or differs")
    return Verification(True, fingerprint=fingerprint, address=instance.get("PublicIpAddress"), instance_id=instance_id)


# -- GCE ---------------------------------------------------------------------------------------------


def _gce_creation(operations, *, project: str, zone: str, name: str) -> str | int:
    """The numeric ID the one successful insert of ``name`` created, or a refusal reason."""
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
    return int(done[0].target_id)


def verify_gce(
    instances,
    operations,
    *,
    project: str,
    zone: str,
    name: str,
    binding: dict | None,
    session_id: int | None = None,
) -> Verification:
    """Verify a GCE Work Node against its binding (database readable) or its insert operation (database down)."""
    if binding is not None:
        expected_id = str(binding.get("provider_instance_id") or "")
        expected_session = str(binding["session_id"])
        recorded_key = binding.get("host_public_key")
        if not expected_id or not recorded_key:
            return _refuse("identity: the binding has no immutable ID or host key")
    else:
        if session_id is None:
            return _refuse("identity: the session is required")
        created = _gce_creation(operations, project=project, zone=zone, name=name)
        if isinstance(created, str):
            return _refuse(f"identity: {created}")
        expected_id, expected_session, recorded_key = str(created), str(session_id), None
    try:
        instance = instances.get(project=project, zone=zone, instance=name)
    except Exception:
        return _refuse("identity: the instance cannot be read")
    if str(instance.id) != expected_id:
        return _refuse("identity: the VM under this name is not the one created")
    labels = dict(instance.labels or {})
    if labels.get("bioaf-session") != expected_session or labels.get("bioaf-managed") != "true":
        return _refuse("identity: the VM's session differs")
    if (
        binding is not None
        and binding.get("launch_attempt_id")
        and labels.get("bioaf-launch") != binding["launch_attempt_id"]
    ):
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
