"""EC2 work node adapter (cleanup item 8b, the AWS analog of gce.py).

Manages EC2 instances for SSH-accessible work nodes, the AWS sibling of
``GceVmInstance`` / ``GCEWorkNodeProvider``. The work-node image is an AMI built
by the Packer ``amazon-ebs`` CodeBuild path (see ``environment_build_service``);
its ``image_uri`` is the deterministic AMI *name*, which this adapter resolves to
an AMI id at launch.

Per-cloud mechanics that differ from GCE but are faithful, not regressions:
  - EC2 RunInstances (vs compute_v1 insert); instances launch into the EKS
    compute-module VPC's public subnet + a work-node security group, with a
    work-node IAM instance profile (S3 access), all from platform_config.
  - The startup script stages inputs / syncs outputs with ``aws s3`` (vs gsutil)
    and s3:// prefixes; the rest (PAM user, SSH, GitHub clone, heartbeat,
    shutdown-sync) is identical to the GCE script.

boto3 lives behind this adapter boundary (the VM authenticates ambiently through
its instance profile, exactly like ``S3StorageProvider`` / the ECR/CodeBuild
providers); no explicit credentials object is threaded.
"""

import asyncio
import re
import gzip
import logging
import uuid

from app.platform.aws_installation import installation_id, ownership_tags
from app.config import compute_mode_for
from app.settings_contract import ComputeMode, is_simulated
from app.adapters.base import NOT_DISCOVERED, VmInstance, WorkNodeProvider
from app.adapters.capabilities import ProviderCapabilities
from app.adapters.models import (
    TerminationResult,
    VmInfo,
    VmStatus,
    to_service_state,
)
from app.exceptions import ValidationError
from app.platform.shell_args import shell_join
from app.adapters.work_nodes.startup import EACH_FILE, StartupTooling, render_startup_script

from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.platform.work_node_evidence import LaunchFacts
    from app.platform.work_node_inventory import Placement, ReportEvidence, ReportIdentities, RequestOutcome
    from app.platform.work_node_journal import LaunchRequest

logger = logging.getLogger("bioaf.adapters.work_nodes.ec2")

# In-memory session store for local mode
_local_vms: dict[str, dict] = {}

# Sentinel: the provider could not say whether an instance exists.
_UNKNOWN = object()

# EC2 instance state -> the neutral status strings the work-node service expects
# (the same vocabulary the GCE adapter emits).
_EC2_STATE_MAP = {
    "pending": "starting",
    "running": "running",
    "shutting-down": "stopping",
    "stopping": "stopping",
    "stopped": "stopped",
    "terminated": "stopped",
}


# The loop variable `find -exec sh -c '...' sh {} +` binds each found name to.
_EACH_FILE = EACH_FILE


def _s3_tags(metadata: dict[str, str]) -> list[str]:
    """The aws CLI option writing ``metadata`` as each object's user metadata."""
    return ["--metadata", ",".join(f"{k}={v}" for k, v in metadata.items())]


def _s3_commands():
    """The storage BAL's S3 command builder (pure command text; no client or configuration is used)."""
    from app.adapters.storage.s3 import S3StorageProvider
    from app.settings_contract import ComputeMode

    return S3StorageProvider(mode=ComputeMode.KUBERNETES)


def _capture_each(scripts_prefix: str, metadata: dict[str, str]) -> str:
    """The per-file copy `find -exec sh -c` runs: each found name is an argument, never re-parsed."""
    copy = shell_join(["aws", "s3", "cp", *_s3_tags(metadata), _EACH_FILE, scripts_prefix])
    return f"for f do {copy} || exit 1; done"


EC2_STARTUP_TOOLING = StartupTooling(
    label="S3",
    tool="aws s3",
    scheme="s3",
    copy_in=lambda uri, dest: shell_join(["aws", "s3", "cp", uri, dest]),
    copy_in_version=lambda uri, dest, version: _s3_commands().cli_copy_in_version_call(uri, dest, version),
    copy_in_version_setup=lambda: _s3_commands().cli_copy_in_version_setup(),
    sync_out=lambda local, prefix, metadata: shell_join(
        ["aws", "s3", "sync", "--no-follow-symlinks", *_s3_tags(metadata), local, prefix]
    ),
    capture_each=_capture_each,
)


def _build_ec2_startup_script(vm_spec: dict) -> str:
    """The EC2 user-data startup script (the shared Work Node sequence with aws s3 commands)."""
    return render_startup_script(vm_spec, EC2_STARTUP_TOOLING)


# EC2 limits raw user data to 16 KB (before base64). The script is sent gzip-compressed, which the
# Ubuntu image's cloud-init decodes; a payload that still does not fit is refused before sending.
EC2_USER_DATA_LIMIT = 16 * 1024


def _host_key_fingerprint(public_key: str | None) -> str | None:
    from app.platform.ssh_fingerprint import key_fingerprint

    return key_fingerprint(public_key)


def encode_user_data(script: str) -> bytes:
    """The bytes RunInstances is sent for ``script``: gzip (deterministic), within EC2's limit, or refused."""
    payload = gzip.compress(script.encode(), compresslevel=9, mtime=0)
    if len(payload) > EC2_USER_DATA_LIMIT:
        raise ValidationError(
            "This work node has too many input files to start on AWS in one launch. "
            "Choose fewer input files, then launch again."
        )
    return payload


# The one documented RunInstances refusal that proves a zone has no capacity for this request (step 11):
# only this one lets placement move to another zone.
_CAPACITY_REFUSAL = "InsufficientInstanceCapacity"
# Other documented errors that launched nothing but do not mean "try another zone".
_OTHER_CAPACITY_ERRORS = {"InsufficientHostCapacity", "InsufficientReservedInstanceCapacity", "InsufficientCapacity"}
_QUOTA_ERRORS = {"InstanceLimitExceeded", "VcpuLimitExceeded", "MaxSpotInstanceCountExceeded"}
_PERMISSION_ERRORS = {"UnauthorizedOperation", "AccessDenied", "AuthFailure", "Blocked", "OptInRequired"}
# Throttling is a refusal to answer, not a refusal to create: the request may still have been processed.
_THROTTLING_ERRORS = {"RequestLimitExceeded", "Throttling", "ThrottlingException"}


def sent_more_than_once(exc) -> bool:
    """Whether the SDK retried the request an error answers: an earlier send may have been accepted, so the
    final answer proves nothing about it. The one rule for every EC2 request that creates or ends a VM."""
    response = getattr(exc, "response", None) or {}
    return int((response.get("ResponseMetadata") or {}).get("RetryAttempts") or 0) > 0


def classify_run_instances_error(exc) -> tuple[str, str | None]:
    """(kind, reason) for a RunInstances error: ("refused", reason) when AWS proves nothing was launched,
    ("uncertain", None) otherwise (a server error may have been processed; transport loss is no answer)."""
    from botocore.exceptions import ClientError

    if not isinstance(exc, ClientError):
        return "uncertain", None
    response = getattr(exc, "response", {}) or {}
    code = (response.get("Error") or {}).get("Code", "")
    status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    if sent_more_than_once(exc):
        # The SDK sent this request more than once: an earlier send may have been accepted (its answer was
        # lost), so the final refusal proves nothing about it and no other zone may be tried.
        return "uncertain", None
    if code == _CAPACITY_REFUSAL:
        return "refused", "capacity"
    if code in _OTHER_CAPACITY_ERRORS:
        return "refused", "rejected"
    if code in _THROTTLING_ERRORS:
        return "uncertain", None
    if code in _QUOTA_ERRORS:
        return "refused", "quota"
    if code in _PERMISSION_ERRORS:
        return "refused", "permission"
    if isinstance(status, int) and 400 <= status < 500:
        return "refused", "invalid_configuration"
    return "uncertain", None


_REGION_OF_ZONE = re.compile(r"^[a-z]{2}(?:-[a-z]+)+-\d+")


def bound_region(binding: dict) -> str:
    """The Region a bound EC2 instance lives in, from recorded evidence only: the launch's recorded Region,
    else the one its recorded Availability Zone names (``us-west-1a``, a Local Zone ``us-west-2-lax-1a`` or a
    Wavelength Zone ``us-east-1-wl1-bos-wlz-1`` all begin with their Region). Never the configured Region."""
    if binding.get("region"):
        return str(binding["region"])
    match = _REGION_OF_ZONE.match(str(binding.get("zone") or ""))
    return match.group(0) if match else ""


class Ec2VmInstance(VmInstance):
    """EC2 VM lifecycle backend (boto3), with local mode for development.

    Implements the cloud-neutral VmInstance primitive (provision/delete/inspect/
    list) for EC2 and carries the work-node session orchestration (readiness
    poll, SSH output sync, DB session updates). ``Ec2WorkNodeProvider`` rides on
    this under the WorkNodeProvider names, exactly as GCE does.
    """

    def __init__(self, session_factory=None, *, mode: ComputeMode | None = None):
        self._mode = compute_mode_for(mode)
        self._session_factory = session_factory
        self._aws_config: dict | None = None
        # Deletion is confirmed by polling the instance state (seconds between polls, poll count).
        self._delete_poll_interval: float = 5
        self._delete_poll_attempts: int = 24

    @property
    def is_local(self) -> bool:
        return is_simulated(self._mode)

    async def load_config(self, force: bool = False) -> dict:
        """Read AWS work-node config from platform_config. Caches the result.

        The neutral counterpart of the GCE adapter's ``load_gcp_config`` (the
        registry calls ``load_config`` on whichever work-node backend is active).
        """
        if self._aws_config is not None and not force:
            return self._aws_config

        if not self._session_factory:
            # Nothing to read from: keep what was given (or nothing).
            self._aws_config = self._aws_config or {}
            return self._aws_config

        async with self._session_factory() as session:
            from app.platform.platform_config_service import PlatformConfigService

            self._aws_config = await PlatformConfigService.get_many(
                session,
                [
                    "aws_region",
                    "aws_account_id",
                    "working_bucket_name",
                    "aws_work_node_subnet_id",
                    "aws_work_node_subnets",
                    "aws_work_node_security_group_id",
                    "aws_work_node_instance_profile",
                    # "false" after a confirmed compute teardown, which keeps the networking keys above.
                    "compute_deployed",
                ],
            )

        return self._aws_config

    def _client(self, service: str, region: str | None = None):
        """Construct a boto3 client (ambient instance-profile credentials), in ``region`` when given (a
        bound VM's recorded Region), else the configured one."""
        import boto3

        from botocore.config import Config

        cfg = {**(self._aws_config or {}), **({"aws_region": region} if region else {})}
        # Bounded: no call (or the claim or lock a caller holds) waits on an unresponsive endpoint, and the
        # SDK's own retries are few, so an unanswered request is reported rather than hidden.
        bounded = Config(connect_timeout=10, read_timeout=60, retries={"mode": "standard", "total_max_attempts": 3})
        return boto3.client(service, region_name=(cfg.get("aws_region") or None), config=bounded)

    async def provision(self, vm_spec: dict) -> VmInfo:
        if self.is_local:
            return self._local_launch_vm(vm_spec)
        from app.adapters.base import provision_first_candidate

        return await provision_first_candidate(self, vm_spec)

    async def delete(self, instance_name: str, zone: str, **kwargs) -> TerminationResult:
        """The VmInstance primitive: request deletion (no save; the Work Node Stop owner saves first)."""
        if self.is_local:
            return self._local_terminate_vm(instance_name)
        accepted = await self.delete_instance({"instance_name": instance_name, "zone": zone, **kwargs})
        return TerminationResult(status=to_service_state("stopping" if accepted else "unknown"))

    async def inspect(self, instance_name: str, zone: str) -> VmStatus:
        if self.is_local:
            return self._local_get_vm_status(instance_name)
        return await self._ec2_get_vm_status(instance_name, zone)

    async def list_instances(self, filters: dict | None = None) -> list[VmStatus]:
        if self.is_local:
            return self._local_list_vms(filters)
        return await self._ec2_list_vms(filters)

    # -- EC2 API implementations --

    def _clean(self, value) -> str:
        return value if value and value != "null" else ""

    async def launch_target(self, vm_spec: dict, discovery=NOT_DISCOVERED):
        """The deployed subnets a new launch may use, from a fresh read of this deployment's configuration.

        ``aws_work_node_subnets`` (versioned JSON) lists every candidate in index order; index zero must be
        the subnet ``aws_work_node_subnet_id`` names, or the two keys come from different deployments and
        nothing is launched. A deployment from before that output has its one subnet as the only candidate.
        One candidate per availability zone, first wins (zonal idempotency).
        """
        import json

        from app.platform.work_node_inventory import LaunchTarget, Placement

        if self.is_local:
            return LaunchTarget(
                "ec2", "local", "local", (Placement(zone="us-west-1a", subnet_id="local"),), simulated=True
            )
        cfg = await self.load_config(force=True)
        subnet_id = self._clean(cfg.get("aws_work_node_subnet_id"))
        torn_down = self._clean(cfg.get("compute_deployed")) == "false"
        if torn_down or not subnet_id or not self._clean(cfg.get("aws_work_node_security_group_id")):
            raise ValidationError("Work-node networking is not deployed. Deploy compute infrastructure first.")
        region = self._clean(cfg.get("aws_region"))
        account = self._clean(cfg.get("aws_account_id"))
        refused = ValidationError(
            "This installation's Work Node networking does not match one deployment. "
            "Refresh the compute deployment, then launch again."
        )
        # The whole deployment, not only its network: the Region and account it lives in, and the instance
        # profile every Work Node runs as. A launch never proceeds on part of one.
        if not region or not account or not self._clean(cfg.get("aws_work_node_instance_profile")):
            raise refused
        raw = self._clean(cfg.get("aws_work_node_subnets"))
        if not raw:
            return LaunchTarget(
                "ec2",
                account,
                region,
                (Placement(zone=None, subnet_id=subnet_id),),
                deployment=self._snapshot(cfg, vm_spec),
                answer_correlation="instance_id",  # a RunInstances reply names its instance
                answered_by_field="idempotency",  # the instance reports the ClientToken it was launched with
            )
        try:
            doc = json.loads(raw)
        except ValueError:
            raise refused from None
        subnets = doc.get("subnets") if isinstance(doc, dict) else None
        if (
            not isinstance(doc, dict)
            or doc.get("version") != 1
            or not isinstance(doc.get("vpc_id"), str)
            or not doc["vpc_id"].strip()
            or not isinstance(subnets, list)
            or not subnets
            or not all(
                isinstance(s, dict)
                and isinstance(s.get("id"), str)
                and s["id"].strip()
                and isinstance(s.get("availability_zone"), str)
                and s["availability_zone"].strip()
                for s in subnets
            )
            # Each subnet is one request's identity (its journal key): one subnet named twice is not one deployment.
            or len({s["id"] for s in subnets}) != len(subnets)
            or subnets[0]["id"] != subnet_id
            # Every candidate is an Availability Zone of this deployment's Region (``us-west-1`` + a letter).
            or not all(_zone_in_region(s["availability_zone"], region) for s in subnets)
        ):
            raise refused
        placements: list[Placement] = []
        zones: set[str] = set()
        for s in subnets:
            if s["availability_zone"] in zones:
                continue
            zones.add(s["availability_zone"])
            placements.append(Placement(zone=s["availability_zone"], subnet_id=s["id"]))
        return LaunchTarget(
            "ec2",
            account,
            region,
            tuple(placements),
            network=doc["vpc_id"],
            deployment=self._snapshot(cfg, vm_spec),
            answer_correlation="instance_id",  # a RunInstances reply names its instance
            answered_by_field="idempotency",  # the instance reports the ClientToken it was launched with
        )

    def _snapshot(self, cfg: dict, vm_spec: dict | None = None) -> tuple[tuple[str, str], ...]:
        """The deployment values a request is sent with, read once with the target: among them the complete
        set of security groups (the Work Node group, and the backend sync group on the private route), which
        the request attaches and every identity check expects."""
        base = self._clean(cfg.get("aws_work_node_security_group_id"))
        values = {
            "security_group_id": base,
            "security_group_ids": ",".join(_request_groups(base, vm_spec or {})) if base else None,
            "instance_profile": self._clean(cfg.get("aws_work_node_instance_profile")),
            "account_id": self._clean(cfg.get("aws_account_id")),
            "region": self._clean(cfg.get("aws_region")),
        }
        return tuple(sorted((k, v) for k, v in values.items() if v))

    async def offered_zones(self, vm_spec: dict, target) -> set[str] | None:
        """The candidate zones whose offerings include the requested instance type (one bounded lookup)."""
        if self.is_local:
            return None
        native = vm_spec.get("native_machine_type")
        zones = [p.zone for p in target.placements if p.zone]
        if not native or not zones:
            return None
        try:
            ec2 = self._client("ec2")
            resp = await asyncio.to_thread(
                lambda: ec2.describe_instance_type_offerings(
                    LocationType="availability-zone",
                    Filters=[
                        {"Name": "instance-type", "Values": [native]},
                        {"Name": "location", "Values": zones},
                    ],
                )
            )
        except Exception as exc:
            logger.warning("Could not read %s offerings: %s", native, type(exc).__name__)
            return None
        return {o.get("Location") for o in resp.get("InstanceTypeOfferings", []) if o.get("InstanceType") == native}

    async def incompatible_image(self, vm_spec: dict, target) -> str | None:
        """The pinned AMI's architecture and boot mode against the instance type's supported ones."""
        native = vm_spec.get("native_machine_type")
        image_id = vm_spec.get("image_id")
        if self.is_local or not native or not image_id:
            return None
        try:
            ec2 = self._client("ec2")
            images = await asyncio.to_thread(lambda: ec2.describe_images(ImageIds=[image_id]).get("Images", []))
            types = await asyncio.to_thread(
                lambda: ec2.describe_instance_types(InstanceTypes=[native]).get("InstanceTypes", [])
            )
        except Exception as exc:
            logger.warning("Could not read %s or %s for compatibility: %s", image_id, native, type(exc).__name__)
            return "unverifiable"  # an unread fact is never taken as compatible
        if not images or not types:
            return "unverifiable"
        image, shape = images[0], types[0]
        architectures = (shape.get("ProcessorInfo") or {}).get("SupportedArchitectures") or []
        modes = shape.get("SupportedBootModes") or []
        if not image.get("Architecture") or not architectures or not modes:
            return "unverifiable"  # every fact the decision needs, or no decision
        if image["Architecture"] not in architectures:
            return "architecture"
        # An AMI without a recorded boot mode boots as its architecture's default (AWS: x86-64 legacy BIOS).
        boot = image.get("BootMode") or ("uefi" if image["Architecture"] == "arm64" else "legacy-bios")
        if boot not in modes and not (boot == "uefi-preferred" and set(modes) & {"uefi", "legacy-bios"}):
            return "boot_mode"
        return None

    async def inspect_image(self, reference: dict) -> list | None:
        """The AMIs a launch reference names, as neutral facts (see ``vm_image_policy``).

        A recorded build is read by its immutable ID; a legacy name by an owner-scoped name filter (every
        namesake, so the caller can refuse ambiguity); a legacy raw ID by its ID. None: unreadable.
        """
        from app.platform.vm_image_policy import VmImageFacts

        if self.is_local:
            return [VmImageFacts(image_id="local-image", name="local", owned=True, private=True, available=True)]
        await self.load_config()
        account = self._clean((self._aws_config or {}).get("aws_account_id"))
        image_id = reference.get("image_id")
        uri = reference.get("image_uri") or ""
        try:
            ec2 = self._client("ec2")
            if image_id or uri.startswith("ami-"):
                resp = await asyncio.to_thread(lambda: ec2.describe_images(ImageIds=[image_id or uri], Owners=["self"]))
            else:
                resp = await asyncio.to_thread(
                    lambda: ec2.describe_images(Owners=["self"], Filters=[{"Name": "name", "Values": [uri]}])
                )
        except Exception as exc:
            code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code", "")
            if code in ("InvalidAMIID.NotFound", "InvalidAMIID.Unavailable"):
                return []
            logger.warning("Could not read the work node image %s: %s", image_id or uri, type(exc).__name__)
            return None
        return [
            VmImageFacts(
                image_id=i.get("ImageId", ""),
                name=i.get("Name", ""),
                owned=bool(account) and i.get("OwnerId") == account,
                private=i.get("Public") is False,
                available=i.get("State") == "available",
            )
            for i in resp.get("Images", [])
        ]

    def _run_kwargs(self, vm_spec: dict, placement, idempotency: str | None) -> dict:
        """The RunInstances request for one candidate placement (subnet), with its own ClientToken."""
        # Only the deployment snapshot the target was read with (``vm_spec["deployment"]``), never a later read:
        # subnet, security group, profile and ownership all come from the same deployment.
        # A direct caller without one (the legacy ``launch_vm``) gets a single snapshot taken now.
        snapshot = vm_spec.get("deployment") or dict(self._snapshot(self._aws_config or {}, vm_spec))
        cfg = {
            "aws_work_node_security_group_id": snapshot.get("security_group_id"),
            "aws_work_node_instance_profile": snapshot.get("instance_profile"),
            "aws_account_id": snapshot.get("account_id"),
            "aws_region": snapshot.get("region"),
        }
        security_group_id = self._clean(cfg.get("aws_work_node_security_group_id"))
        instance_profile = self._clean(cfg.get("aws_work_node_instance_profile"))
        if not placement.subnet_id or not security_group_id:
            raise ValidationError("Work-node networking is not deployed. Deploy compute infrastructure first.")
        session_id = vm_spec.get("session_id", 0)
        user_id = vm_spec.get("user_id", 0)
        instance_type = vm_spec.get("native_machine_type")
        if not vm_spec.get("image_uri"):
            raise ValidationError("No image_uri provided for work node")
        # Only the image the service verified and pinned (step 11): never a name lookup or a raw ID here.
        ami_id = vm_spec.get("image_id") if vm_spec.get("image_verified") else None
        if not ami_id:
            raise ValidationError("The work node image was not verified, so nothing was launched.")
        owned = ownership_tags(cfg.get("aws_account_id"), cfg.get("aws_region"))
        run_kwargs: dict = {
            "ImageId": ami_id,
            "InstanceType": instance_type,
            "MinCount": 1,
            "MaxCount": 1,
            # The service generated and committed the sync key and host identity before this call;
            # only their public halves (and the node's own host key) are in the spec.
            "UserData": encode_user_data(_build_ec2_startup_script(vm_spec)),
            "BlockDeviceMappings": [
                {
                    "DeviceName": "/dev/sda1",
                    "Ebs": {
                        "VolumeSize": vm_spec.get("boot_disk_gb", 100),
                        "VolumeType": "gp3",
                        "DeleteOnTermination": True,
                    },
                }
            ],
            # A public IP regardless of the subnet default, so the operator/users
            # can reach SSH (the AWS analog of the GCE external NAT).
            "NetworkInterfaces": [
                {
                    "DeviceIndex": 0,
                    "SubnetId": placement.subnet_id,
                    "Groups": (snapshot.get("security_group_ids") or "").split(",")
                    if snapshot.get("security_group_ids")
                    else _request_groups(security_group_id, vm_spec),
                    "AssociatePublicIpAddress": True,
                    "DeleteOnTermination": True,
                }
            ],
            "TagSpecifications": [
                {
                    "ResourceType": "instance",
                    "Tags": [
                        {"Key": "Name", "Value": f"bioaf-worknode-{session_id}"},
                        {"Key": "bioaf-session", "Value": str(session_id)},
                        {"Key": "bioaf-user", "Value": str(user_id)},
                        {"Key": "bioaf-managed", "Value": "true"},
                        {"Key": "bioaf-launch", "Value": str(vm_spec.get("launch_attempt_id") or "")},
                        # Only the host key's OpenSSH SHA256 fingerprint (never the key or user data): an
                        # operator verifies the node against it with bioAF down. Fixed at creation (IAM).
                        *(
                            [{"Key": "bioaf-host-key-sha256", "Value": fingerprint}]
                            if (fingerprint := _host_key_fingerprint(vm_spec.get("host_public_key")))
                            else []
                        ),
                        *owned,
                    ],
                },
                # The narrowed app policy (plan 04B) creates only volumes and interfaces that carry
                # this installation's ownership tag.
                {"ResourceType": "volume", "Tags": [{"Key": "bioaf-managed", "Value": "true"}, *owned]},
                {"ResourceType": "network-interface", "Tags": [{"Key": "bioaf-managed", "Value": "true"}, *owned]},
            ],
        }
        if instance_profile:
            run_kwargs["IamInstanceProfile"] = {"Name": instance_profile}
        # Instance metadata: session tokens required (IMDSv2) and one network hop, set explicitly rather than
        # assumed from an account default; the node's own processes use it, nothing beyond the host can.
        run_kwargs["MetadataOptions"] = {
            "HttpTokens": "required",
            "HttpEndpoint": "enabled",
            "HttpPutResponseHopLimit": 1,
        }
        # One stable token per candidate request: AWS returns this request's instance, never a second one,
        # and the instance can be found by it. Tokens are zonal, so each subnet has its own.
        if idempotency:
            run_kwargs["ClientToken"] = idempotency
        return run_kwargs

    async def send_request(
        self,
        vm_spec: dict,
        placement: "Placement",
        *,
        idempotency: str | None,
        report: "ReportEvidence | None" = None,
    ) -> "RequestOutcome":
        # ``report`` (intermediate evidence): RunInstances answers in one reply, so there is none to record early.
        """Send one RunInstances request for ``placement`` and report what its reply proves (RequestOutcome).

        Never raises for a provider answer: a documented refusal is ``refused`` with its reason, anything
        else (a 5xx, throttling, a lost or timed-out reply) is ``uncertain``. Configuration errors found
        before sending raise ValidationError (nothing was sent).
        """
        from app.platform.work_node_inventory import ManagedInstance, RequestOutcome

        if self.is_local:
            info = self._local_launch_vm(vm_spec)
            return RequestOutcome(
                "created",
                instance=ManagedInstance(
                    name=info.instance_name,
                    session_id=str(vm_spec.get("session_id")),
                    zone=info.zone,
                    provider_instance_id=info.instance_name,
                    launch_attempt_id=vm_spec.get("launch_attempt_id"),
                    state="running",
                ),
                detail="local",
            )
        run_kwargs = self._run_kwargs(vm_spec, placement, idempotency)
        # Sent in the snapshot's Region (the target the request was journalled with), never a later configuration.
        snapshot = vm_spec.get("deployment") or dict(self._snapshot(self._aws_config or {}))
        ec2 = self._client("ec2", region=snapshot.get("region"))
        try:
            result = await asyncio.to_thread(lambda: ec2.run_instances(**run_kwargs))
        except Exception as exc:
            kind, reason = classify_run_instances_error(exc)
            code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code") or type(exc).__name__
            logger.warning(
                "RunInstances for work node %s in %s: %s (%s)", vm_spec.get("session_id"), placement.key, kind, code
            )
            return RequestOutcome(kind, reason=reason, detail=str(code))
        instance = result["Instances"][0]
        instance_id = instance["InstanceId"]
        az = instance.get("Placement", {}).get("AvailabilityZone", "") or placement.zone
        logger.info("Launched EC2 work node %s (%s) in %s", instance_id, run_kwargs["InstanceType"], az)
        return RequestOutcome(
            "created",
            instance=ManagedInstance(
                name=instance_id,
                session_id=str(vm_spec.get("session_id")),
                zone=az,
                provider_instance_id=instance_id,
                launch_attempt_id=vm_spec.get("launch_attempt_id"),
                native_type=instance.get("InstanceType") or run_kwargs["InstanceType"],
                image_id=instance.get("ImageId") or run_kwargs["ImageId"],
                state=(instance.get("State") or {}).get("Name"),
                answered_by=instance.get("ClientToken") or None,  # the token the instance itself reports
            ),
            detail=str(result.get("OwnerId") or ""),
        )

    async def observe_instance(self, binding: dict, *, report=None):
        """One read of the bound instance (InstanceObservation); never raises (``report``: see the BAL)."""
        from app.platform.work_node_inventory import InstanceObservation, foreign_binding

        if foreign_binding(binding, backend="ec2", simulated=self.is_local):
            # The row and its journal disagree, or another backend bound it: nothing is read.
            return InstanceObservation(state="unknown")
        if self.is_local:
            return InstanceObservation(state="running", identity_matches=True, external_address="127.0.0.1")
        region = bound_region(binding)
        if not region:
            # No Region recorded for this VM: the configured one is never taken as its (nothing is read).
            return InstanceObservation(state="unknown")
        try:
            await self.load_config()
            ec2 = self._client("ec2", region=region)
        except Exception:
            return InstanceObservation(state="unknown")
        inst = await self._describe_instance(ec2, binding["instance_name"])
        if inst is _UNKNOWN:
            return InstanceObservation(state="unknown")
        if inst is None:
            # NotFound also answers while DescribeInstances lags a create: never proof of termination alone.
            return InstanceObservation(state="absent", absence_proven=False)
        recorded_id = str(binding.get("provider_instance_id") or "")
        if report is not None and recorded_id and str(inst.get("InstanceId") or "") not in ("", recorded_id):
            await report(str(inst["InstanceId"]))  # another instance answered for the bound one: evidence first
        from app.platform.work_node_inventory import target_mismatch

        tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
        state = inst.get("State", {}).get("Name", "")
        why = target_mismatch(
            binding,
            instance_id=inst.get("InstanceId"),
            labels=tags,
            zone=inst.get("Placement", {}).get("AvailabilityZone") or None,
            subnet=inst.get("SubnetId"),
            network=inst.get("VpcId"),
            image_id=inst.get("ImageId"),
            check_image=state == "running",
            provider="ec2",
            account=inst.get("_owner"),
            installation=installation_id(binding.get("account"), binding.get("region"))
            if binding.get("account") and binding.get("region")
            else None,
            deployment_facts={
                "security_group_ids": [g.get("GroupId") for g in inst.get("SecurityGroups") or []],
                "instance_profile": (inst.get("IamInstanceProfile") or {}).get("Arn"),
            },
            check_deployment=state in ("pending", "running", "stopping", "stopped"),
            # A terminated instance's network interfaces are gone: it names no subnet or VPC any more.
            attached=state != "terminated",
        )
        if why:
            logger.warning("Work node instance %s is not the recorded target (%s)", inst.get("InstanceId"), why)
        matches = why is None
        mapped = {"pending": "pending", "running": "running", "shutting-down": "stopping", "stopping": "stopping"}
        from app.platform.work_node_evidence import DELETION_DELETED, DELETION_DELETING, DELETION_NONE

        return InstanceObservation(
            # The provider's deletion facts, normalized like every provider's: terminated is deleted, shutting-down is
            # being deleted.
            deletion={"terminated": DELETION_DELETED, "shutting-down": DELETION_DELETING}.get(state, DELETION_NONE),
            state=mapped.get(
                state, "terminated" if state == "terminated" else "stopped" if state == "stopped" else "unknown"
            ),
            identity_matches=matches,
            instance_id=inst.get("InstanceId"),
            external_address=inst.get("PublicIpAddress"),
            internal_address=inst.get("PrivateIpAddress"),
            native_type=inst.get("InstanceType"),
            image_id=inst.get("ImageId"),
        )

    def output_sync_command(self, prefix_uri: str) -> str:
        """The node-side copy of /outputs to ``prefix_uri`` (links are not followed)."""
        return shell_join(["aws", "s3", "sync", "--no-follow-symlinks", "/outputs", prefix_uri])

    async def delete_instance(self, binding: dict, *, on_sent=None, report=None) -> bool | None:
        """Request termination of the bound instance by its immutable ID: True accepted, False refused (an
        answer that terminated nothing), None unanswered (it may have been). TerminateInstances names the instance
        by its immutable ID and reads no other, so there is nothing to ``report``."""
        from app.platform.work_node_inventory import foreign_binding

        if foreign_binding(binding, backend="ec2", simulated=self.is_local):
            return False  # never acted on a binding its row and journal disagree on, or another backend's
        region = bound_region(binding)
        if not region:
            return False  # no recorded Region: nothing is terminated in the configured one
        instance_id = binding.get("provider_instance_id") or binding["instance_name"]
        try:
            await self.load_config()
            ec2 = self._client("ec2", region=region)
            await asyncio.to_thread(lambda: ec2.terminate_instances(InstanceIds=[instance_id]))
            return True
        except Exception as exc:
            from botocore.exceptions import ClientError

            logger.warning("Termination of work node %s not accepted: %s", instance_id, type(exc).__name__)
            status = (getattr(exc, "response", None) or {}).get("ResponseMetadata", {}).get("HTTPStatusCode")
            if (
                isinstance(exc, ClientError)
                and isinstance(status, int)
                and 400 <= status < 500
                and not sent_more_than_once(exc)
            ):
                return False
            return None  # unanswered, a server error, or a refusal after retries: it may have terminated

    async def settle_deletion(self, binding: dict, *, operation: str | None) -> str:
        """EC2 keeps no record of a TerminateInstances call the app can read without account-wide CloudTrail
        access (owner decision: not granted), so an unanswered termination is never settled here: unknown,
        and the Stop stays ``delete_unconfirmed`` for the operator."""
        return "unknown"

    async def readiness_failure(self, binding: dict, last_state: str | None) -> tuple[str, str]:
        """Why a bound instance did not become ready: (failure_reason, message) for the user."""
        from app.adapters.failure_classification import FAILURE_REASON_UNKNOWN

        if last_state in ("terminated", "stopped", "stopping"):
            return FAILURE_REASON_UNKNOWN, f"Instance entered {last_state} state before becoming ready."
        return FAILURE_REASON_UNKNOWN, f"Instance did not become reachable within 5 minutes (last state: {last_state})."

    async def _describe_instance(self, ec2, instance_id: str):
        """The instance dict, None when AWS confirms it does not exist, or _UNKNOWN."""
        try:
            resp = await asyncio.to_thread(lambda: ec2.describe_instances(InstanceIds=[instance_id]))
        except Exception as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", "") if hasattr(exc, "response") else ""
            if code == "InvalidInstanceID.NotFound":
                return None
            logger.warning("Could not describe EC2 work node %s: %s", instance_id, exc)
            return _UNKNOWN
        reservations = resp.get("Reservations", [])
        if not reservations or not reservations[0].get("Instances"):
            return None
        # The account that owns the reservation, compared with the recorded deployment's.
        return {**reservations[0]["Instances"][0], "_owner": reservations[0].get("OwnerId")}

    async def _ec2_get_vm_status(self, instance_name: str, zone: str) -> VmStatus:
        ec2 = self._client("ec2")
        try:
            resp = await asyncio.to_thread(lambda: ec2.describe_instances(InstanceIds=[instance_name]))
            inst = resp["Reservations"][0]["Instances"][0]
            state = inst.get("State", {}).get("Name", "")
            return VmStatus(
                instance_name=instance_name,
                status=to_service_state(_EC2_STATE_MAP.get(state, "unknown")),
                zone=inst.get("Placement", {}).get("AvailabilityZone", zone),
                external_ip=inst.get("PublicIpAddress"),
            )
        except Exception:
            return VmStatus(instance_name=instance_name, status=to_service_state("unknown"), zone=zone)

    async def _ec2_list_vms(self, filters: dict | None = None) -> list[VmStatus]:
        ec2 = self._client("ec2")
        try:
            resp = await asyncio.to_thread(
                lambda: ec2.describe_instances(
                    Filters=[
                        {"Name": "tag:bioaf-managed", "Values": ["true"]},
                        {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]},
                    ]
                )
            )
            vms: list[VmStatus] = []
            for reservation in resp.get("Reservations", []):
                for inst in reservation.get("Instances", []):
                    tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
                    vms.append(
                        VmStatus(
                            instance_name=inst["InstanceId"],
                            status=to_service_state(
                                _EC2_STATE_MAP.get(inst.get("State", {}).get("Name", ""), "unknown")
                            ),
                            zone=inst.get("Placement", {}).get("AvailabilityZone", ""),
                            external_ip=inst.get("PublicIpAddress"),
                            session_id=tags.get("bioaf-session", ""),
                            user_id=tags.get("bioaf-user", ""),
                        )
                    )
            return vms
        except Exception:
            logger.exception("Failed to list EC2 work nodes")
            return []

    async def launch_facts(
        self,
        requests: "Sequence[LaunchRequest]",
        *,
        session_id: int,
        attempt_id: str | None = None,
        deployment: dict | None = None,
        report: "ReportIdentities | None" = None,
        inventory: bool = False,
    ) -> "LaunchFacts":
        """Every EC2 fact about a launch's recorded RunInstances requests, normalized and undecided
        (``work_node_evidence``): every instance launched with one of the attempt's client tokens (all pages, any
        state) or under a reported instance ID, its visibility and its deletion state. Each page's instances are
        passed to ``report`` as soon as the page is read; a ``report`` that fails stops the read.
        DescribeInstances is eventually consistent: a request with no instance found stays unknown. ``inventory``:
        also every instance tagged for this launch in the recorded Region (``with_listing``)."""
        from app.platform.work_node_evidence import (
            DELETION_DELETED,
            DELETION_DELETING,
            DELETION_NONE,
            REQUEST_MADE,
            REQUEST_UNKNOWN,
            InstanceFact,
            LaunchFacts,
            with_listing,
        )
        from app.platform.work_node_journal import coerce_requests

        live = [r for r in coerce_requests(requests) if r.state != "refused"]
        if not live and not inventory:
            return LaunchFacts()
        if self.is_local:
            return LaunchFacts(requests={r.key: REQUEST_UNKNOWN for r in live}, complete=False)
        tokens = [r.idempotency for r in live if r.idempotency]
        named = {i for r in live for i in r.named_ids}
        regions = {r.region for r in live if r.region} | (
            {str(deployment["region"])} if isinstance(deployment, dict) and deployment.get("region") else set()
        )
        found: dict[str, dict] = {}
        complete = len(regions) == 1  # one launch is one known Region; anything else is not provable

        def owner(inst: dict):
            token = inst.get("ClientToken")
            by_token = next((r for r in live if token and r.idempotency == token), None)
            return by_token or next((r for r in live if inst["InstanceId"] in r.named_ids), None)

        # The deletion progress of a state: a later read showing an earlier state never undoes a deletion seen.
        progress = {"terminated": 2, "shutting-down": 1}

        async def take(instances_seen: list[dict]) -> None:
            new, gone = [], set()
            for inst in instances_seen:
                iid = inst["InstanceId"]
                earlier = found.get(iid)
                state = inst.get("State", {}).get("Name")
                if earlier is not None and progress.get(earlier.get("State", {}).get("Name"), 0) > progress.get(
                    state, 0
                ):
                    inst = earlier  # merged conservatively: the most advanced deletion this read saw stands
                found[iid] = inst
                request = owner(inst)
                if request is not None and iid not in request.named_ids:
                    new.append((request.key, iid))
                if request is not None and progress.get(inst.get("State", {}).get("Name"), 0):
                    gone.add(iid)
            if (new or gone) and report is not None:
                # Identities and deletion evidence of this page, reported together before the next page is read.
                await report(frozenset(new), frozenset(gone))  # a failure stops this read

        if complete:
            try:
                await self.load_config()
                # Read where the requests were sent (their recorded Region), never the current configuration's.
                ec2 = self._client("ec2", region=next(iter(regions)))
            except Exception as exc:
                logger.warning("Could not read the launch of work node %s: %s", session_id, type(exc).__name__)
                complete = False
        if complete and tokens:
            try:
                pages = iter(
                    ec2.get_paginator("describe_instances").paginate(
                        Filters=[{"Name": "client-token", "Values": tokens}]
                    )
                )
            except Exception:
                complete, pages = False, iter(())
            while True:
                # One page at a time, each one's instances reported as soon as it is read: a later page that fails,
                # times out or is cancelled never loses what earlier pages showed.
                try:
                    page = await asyncio.to_thread(next, pages, None)
                except Exception as exc:
                    logger.warning("Could not read the launch of work node %s: %s", session_id, type(exc).__name__)
                    complete = False
                    break
                if page is None:
                    break
                await take([i for res in page.get("Reservations", []) for i in res.get("Instances", [])])
        if complete:
            for iid in sorted(named - set(found)):
                try:
                    inst = await self._describe_instance(ec2, iid)
                except Exception:
                    inst = _UNKNOWN
                if inst is _UNKNOWN:
                    complete = False
                    break
                if inst is not None:
                    await take([inst])
        facts = []
        for iid, inst in found.items():
            request = owner(inst)
            state = inst.get("State", {}).get("Name")
            token = inst.get("ClientToken")
            tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
            facts.append(
                InstanceFact(
                    id=iid,
                    request_key=request.key if request is not None else None,
                    # The provider ties it to a request only through that request's own recorded ClientToken.
                    tied=bool(request is not None and token and request.idempotency == token),
                    visible=state not in ("terminated",),
                    deletion={"terminated": DELETION_DELETED, "shutting-down": DELETION_DELETING}.get(
                        state, DELETION_NONE
                    ),
                    name=iid,
                    zone=inst.get("Placement", {}).get("AvailabilityZone"),
                    session_id=tags.get("bioaf-session"),
                    launch_attempt_id=tags.get("bioaf-launch"),
                    answered_by=token or None,
                    native_type=inst.get("InstanceType"),
                    image_id=inst.get("ImageId"),
                    state=state,
                )
            )
        owned = {f.request_key for f in facts if f.request_key}
        states = {r.key: (REQUEST_MADE if r.key in owned else REQUEST_UNKNOWN) for r in live}
        result = LaunchFacts(instances=tuple(facts), requests=states, complete=complete)
        if not inventory:
            return result
        if not complete:
            return result  # no single recorded Region (or the requests' reads failed): nothing to list it against
        region = next(iter(regions))

        def list_pages(on_page):
            return self.inventory_instances({"region": region}, session_id=session_id, on_page=on_page)

        return await with_listing(result, list_pages, session_id=session_id, attempt_id=attempt_id, report=report)

    async def inventory_instances(self, deployment: dict | None = None, *, session_id=None, on_page=None) -> list:
        """Every existing (not terminated) bioAF Work Node instance in the Region (the recorded ``deployment``'s when
        given, never then the configured one), including stopped ones whose volumes remain, read one page at a time
        (see the base contract for ``session_id`` and ``on_page``). Raises InventoryUnavailable."""
        from app.platform.work_node_inventory import InventoryUnavailable, ManagedInstance

        if self.is_local:
            return []
        filters = [
            {"Name": "tag:bioaf-managed", "Values": ["true"]},
            {
                "Name": "instance-state-name",
                "Values": ["pending", "running", "shutting-down", "stopping", "stopped"],
            },
        ]
        if session_id is not None:
            filters.append({"Name": "tag:bioaf-session", "Values": [str(session_id)]})
        try:
            await self.load_config()
            if deployment is not None and not deployment.get("region"):
                raise InventoryUnavailable("no recorded Region")
            ec2 = (
                self._client("ec2", region=str(deployment["region"])) if deployment is not None else self._client("ec2")
            )
            pages = iter(ec2.get_paginator("describe_instances").paginate(Filters=filters))
        except InventoryUnavailable:
            raise
        except Exception as exc:
            raise InventoryUnavailable(type(exc).__name__) from exc
        found = []
        while True:
            try:
                page = await asyncio.to_thread(next, pages, None)
            except Exception as exc:
                raise InventoryUnavailable(type(exc).__name__) from exc
            if page is None:
                return found
            records = []
            for reservation in page.get("Reservations", []):
                for inst in reservation.get("Instances", []):
                    tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
                    if tags.get("bioaf-role") == "image-builder":
                        continue  # positively an image builder; anything unclassified stays for the safety checks
                    if session_id is not None and tags.get("bioaf-session") != str(session_id):
                        continue
                    iid = str(inst.get("InstanceId") or "")
                    records.append(
                        ManagedInstance(
                            name=iid,
                            session_id=tags.get("bioaf-session"),
                            zone=inst.get("Placement", {}).get("AvailabilityZone") or None,
                            provider_instance_id=iid or None,
                            launch_attempt_id=tags.get("bioaf-launch"),
                            state=inst.get("State", {}).get("Name"),
                            deletion="deleting" if inst.get("State", {}).get("Name") == "shutting-down" else "none",
                        )
                    )
            if on_page is not None:
                await on_page(records)
            found.extend(records)

    # -- Local mode implementations --

    def _local_launch_vm(self, vm_spec: dict) -> VmInfo:
        instance_name = f"bioaf-worknode-local-{uuid.uuid4().hex[:8]}"
        _local_vms[instance_name] = {
            "instance_name": instance_name,
            "status": "running",
            "access_url": "ssh://127.0.0.1:22",
            "zone": "us-west-1a",
        }
        logger.info("Local mode: launched EC2 work node %s", instance_name)
        return VmInfo(
            instance_name=instance_name,
            status=to_service_state("running"),
            zone="us-west-1a",
            access_url="ssh://127.0.0.1:22",
        )

    def _local_terminate_vm(self, instance_name: str) -> TerminationResult:
        _local_vms.pop(instance_name, None)
        logger.info("Local mode: terminated EC2 work node %s", instance_name)
        return TerminationResult(status=to_service_state("stopped"), provider_details={"instance_name": instance_name})

    def _local_get_vm_status(self, instance_name: str) -> VmStatus:
        d = _local_vms.get(instance_name)
        if d:
            return VmStatus(
                instance_name=instance_name,
                status=to_service_state(d.get("status", "unknown")),
                zone=d.get("zone"),
            )
        return VmStatus(instance_name=instance_name, status=to_service_state("unknown"))

    def _local_list_vms(self, filters: dict | None = None) -> list[VmStatus]:
        return [
            VmStatus(
                instance_name=d["instance_name"],
                status=to_service_state(d.get("status", "unknown")),
                zone=d.get("zone"),
            )
            for d in _local_vms.values()
        ]


def _zone_in_region(zone: str, region: str) -> bool:
    """Whether ``zone`` is an Availability Zone name of ``region`` (the Region name and a zone letter)."""
    suffix = zone[len(region) :] if zone.startswith(region) else ""
    return len(suffix) == 1 and suffix.isalpha() and suffix.islower()


def _request_groups(base: str | None, vm_spec: dict) -> list[str]:
    """The security groups one Work Node request attaches, in order: the Work Node group, then the backend
    sync group when the node is reached over the private route."""
    groups = [base] if base else []
    sync = str(vm_spec.get("backend_sync_security_group") or "")
    if vm_spec.get("sync_route") == "private-v1" and sync and sync not in groups:
        groups.append(sync)
    return groups


class Ec2WorkNodeProvider(Ec2VmInstance, WorkNodeProvider):
    """EC2 work-node adapter: an ``Ec2VmInstance`` exposed under the
    ``WorkNodeProvider`` interface the service layer and registry consume (the
    AWS sibling of ``GCEWorkNodeProvider``)."""

    def capabilities(self) -> ProviderCapabilities:
        """EC2 provides on-demand work-node VMs."""
        return ProviderCapabilities(work_nodes=True)

    async def launch_vm(self, vm_spec: dict) -> VmInfo:
        return await self.provision(vm_spec)

    async def get_vm_status(self, instance_name: str, zone: str) -> VmStatus:
        return await self.inspect(instance_name, zone)

    async def list_vms(self, filters: dict | None = None) -> list[VmStatus]:
        return await self.list_instances(filters)
