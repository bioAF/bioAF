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
import gzip
import logging
import posixpath
import uuid
from datetime import datetime, timezone

from app.platform.aws_installation import ownership_tags
from app.config import compute_mode_for
from app.settings_contract import ComputeMode, is_simulated
from app.adapters.base import VmInstance, WorkNodeProvider
from app.adapters.capabilities import ProviderCapabilities
from app.adapters.models import (
    NodeReportResult,
    StoredObject,
    TerminationResult,
    VmInfo,
    VmStatus,
    to_service_state,
)
from app.adapters.work_nodes.sshd_policy import sshd_policy_install_lines
from app.adapters.work_nodes.node_ssh import (
    STOP_DELETE_UNCONFIRMED,
    STOP_SAVE_FAILED,
    STOP_STATE_UNKNOWN,
    REPORT_MISMATCH,
    REPORT_REPORTED,
    REPORT_UNAVAILABLE,
    REPORT_UNREACHABLE,
    NodeSyncError,
    host_key_install_lines,
    read_node_report,
    report_error_outcome,
    run_sync_command,
    sync_outputs_command,
)
from app.exceptions import ValidationError
from app.platform.git_trust import (
    LEGACY_UNVERIFIED_OPTIONS,
    STRICT_OPTIONS,
    github_known_hosts,
    ssh_host,
    write_known_hosts_lines,
)
from app.platform.shell_args import ShellExpr, safe_relative_path, shell_join, shell_word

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
_EACH_FILE = ShellExpr('"$f"')


def _capture_each(scripts_prefix: str) -> str:
    """The per-file copy `find -exec sh -c` runs: each found name is an argument, never re-parsed."""
    copy = shell_join(["aws", "s3", "cp", _EACH_FILE, scripts_prefix])
    return f"for f do {copy} || exit 1; done"


def _build_ec2_startup_script(vm_spec: dict) -> str:
    """Build the EC2 user-data startup script from a work node spec.

    Mirrors the GCE ``_build_startup_script``: the Packer-built AMI already has
    conda, sshd, awscli, and system packages; this configures the user session.
    Object staging uses ``aws s3`` + s3:// prefixes instead of gsutil + gs://.
    """
    creds = vm_spec.get("session_credentials", {})
    username = creds.get("username", "bioaf")
    password_hash = creds.get("password_hash", "")
    home_dir = f"/home/{username}"

    ssh_private_key = vm_spec.get("ssh_private_key", "")
    ssh_public_key = vm_spec.get("ssh_public_key", "")
    heartbeat_token = vm_spec.get("heartbeat_token", "")
    github_repos = vm_spec.get("github_repos", [])
    input_files = vm_spec.get("input_files", [])
    working_bucket = vm_spec.get("working_bucket", "")
    session_id = vm_spec.get("session_id", 0)
    env_name = vm_spec.get("conda_env_name", "base")
    env_label = vm_spec.get("environment_label", "")

    lines = [
        "#!/bin/bash",
        "# Log all output for debugging",
        "exec > >(tee -a /var/log/bioaf-startup.log) 2>&1",
    ]
    host_private_key = vm_spec.get("host_private_key", "")
    host_public_key = vm_spec.get("host_public_key", "")
    if host_private_key and host_public_key:
        lines += host_key_install_lines(host_private_key, host_public_key)
    lines += [
        "",
        "# 1. Create PAM user with session credentials",
        f"useradd -m -d {home_dir} -s /bin/bash {username} || true",
    ]

    if password_hash.startswith("$2"):
        lines.append(f"echo '{username}:{password_hash}' | chpasswd -e")
    else:
        lines.append(f"echo '{username}:{password_hash}' | chpasswd")

    # 1b. Account-scoped SSH login policy (plan 03B, D03-5): the scientist's password works from
    # anywhere without a Work Node range, only inside it with one; bioaf-sync is key-only. Replaces
    # the older global PasswordAuthentication override, which an AWS cloudimg default would beat and
    # which cannot express a range.
    ssh_policy = vm_spec.get("ssh_policy") or {}
    lines += sshd_policy_install_lines(username, list(ssh_policy.get("ranges") or []))

    # 2. SSH keys for GitHub
    if ssh_private_key:
        escaped_key = ssh_private_key.replace("'", "'\\''")
        lines += [
            "",
            "# 2. SSH keys for GitHub",
            f"mkdir -p {home_dir}/.ssh",
            f"printf '%s\\n' '{escaped_key}' > {home_dir}/.ssh/id_rsa",
            f"chmod 600 {home_dir}/.ssh/id_rsa",
        ]
        # Git server trust: shipped GitHub keys plus operator-approved hosts, never a key scan.
        lines += write_known_hosts_lines(
            f"{home_dir}/.ssh/known_hosts", vm_spec.get("git_known_hosts") or github_known_hosts()
        )
        if ssh_public_key:
            escaped_pub = ssh_public_key.replace("'", "'\\''")
            lines.append(f"printf '%s\\n' '{escaped_pub}' > {home_dir}/.ssh/id_rsa.pub")
        lines.append(f"chown -R {username}:{username} {home_dir}/.ssh")

    # 2b. The user's own login key (plan 03B, D03-6): only this user's public key, in their own
    # authorized_keys, with sshd's required ownership and permissions.
    login_public_key = (vm_spec.get("login_public_key") or "").strip()
    if login_public_key:
        safe_login = login_public_key.replace("'", "")
        lines += [
            "",
            "# 2b. The user's login key",
            f"mkdir -p {home_dir}/.ssh",
            f"printf '%s\\n' '{safe_login}' > {home_dir}/.ssh/authorized_keys",
            f"chmod 700 {home_dir}/.ssh",
            f"chmod 600 {home_dir}/.ssh/authorized_keys",
            f"chown -R {username}:{username} {home_dir}/.ssh",
        ]

    # 3. Clone GitHub repos
    if github_repos:
        lines += [
            "",
            "# 3. Clone GitHub repos",
            f"mkdir -p {home_dir}/repos",
        ]
        untrusted = set(vm_spec.get("git_untrusted_hosts") or [])
        strict = STRICT_OPTIONS.format(path=f"{home_dir}/.ssh/known_hosts")
        for repo in github_repos:
            url = repo["git_ssh_url"]
            name = repo["display_name"]
            safe_name = name.replace("'", "'\\''")
            safe_url = url.replace("'", "'\\''")
            host = ssh_host(url)
            # A custom host with no approved key keeps its previous behavior for this repository only
            # (plan 03C deferral; reported to operators). Everything else is verified.
            options = LEGACY_UNVERIFIED_OPTIONS if host and f"{host[0]}:{host[1]}" in untrusted else strict
            lines.append(
                f"cd {home_dir}/repos && "
                f"GIT_SSH_COMMAND='ssh {options} -i {home_dir}/.ssh/id_rsa' "
                f"git clone '{safe_url}' '{safe_name}' || "
                f"echo 'Warning: failed to clone {safe_name}'"
            )
        lines.append(f"chown -R {username}:{username} {home_dir}/repos")

    # 4. Copy input files from object storage (S3)
    if input_files:
        lines += [
            "",
            "# 4. Copy input files from S3",
            "mkdir -p /data",
        ]
        for input_file in input_files:
            # Every operand is one quoted literal (a filename is data, never shell), and the path
            # cannot leave /data. The value is the file's storage_uri (s3:// on AWS).
            rel_path = safe_relative_path(input_file["relative_path"])
            dest_path = f"/data/{rel_path}"
            lines.append(
                f"mkdir -p {shell_word(posixpath.dirname(dest_path))} && "
                + shell_join(["aws", "s3", "cp", input_file["gcs_uri"], dest_path])
                + f" || echo {shell_word('Warning: failed to copy ' + rel_path)}"
            )

    # 5. Create output and scratch directories
    lines += [
        "",
        "# 5. Create output and scratch directories",
        "mkdir -p /outputs /scratch",
        f"chown {username}:{username} /outputs /scratch",
    ]

    # 6. Create bioaf-sync user for backend SSH access (output sync at stop)
    sync_public_key = vm_spec.get("sync_public_key", "")
    if sync_public_key:
        lines += [
            "",
            "# 6. Create bioaf-sync user for output sync",
            "useradd -r -m -s /bin/bash bioaf-sync || true",
            "mkdir -p /home/bioaf-sync/.ssh",
            f"echo '{sync_public_key}' > /home/bioaf-sync/.ssh/authorized_keys",
            "chmod 700 /home/bioaf-sync/.ssh",
            "chmod 600 /home/bioaf-sync/.ssh/authorized_keys",
            "chown -R bioaf-sync:bioaf-sync /home/bioaf-sync/.ssh",
            "# Allow bioaf-sync to read /outputs/ and run aws s3",
            "usermod -aG root bioaf-sync 2>/dev/null || true",
        ]

    # 7. Install shutdown sync service (fallback for unclean stops)
    if working_bucket and session_id:
        s3_output_prefix = f"s3://{working_bucket}/sessions/{session_id}/outputs/"
        s3_scripts_prefix = f"s3://{working_bucket}/sessions/{session_id}/scripts/"
        lines += [
            "",
            "# 7. Install shutdown sync service",
            "cat > /usr/local/bin/bioaf-shutdown-sync.sh << 'SYNCEOF'",
            "#!/bin/bash",
            'if [ -d /outputs ] && [ "$(ls -A /outputs)" ]; then',
            f"  aws s3 sync /outputs {s3_output_prefix}",
            "fi",
            f"find /home -maxdepth 4 "
            r"\( -name '*.ipynb' -o -name '*.Rmd' -o -name '*.R' -o -name '*.py' \) "
            f"-type f "
            f"-exec sh -c {shell_word(_capture_each(s3_scripts_prefix))} sh {{}} +",
            "SYNCEOF",
            "chmod +x /usr/local/bin/bioaf-shutdown-sync.sh",
            "",
            "cat > /etc/systemd/system/bioaf-shutdown-sync.service << 'SVCEOF'",
            "[Unit]",
            "Description=bioAF output sync on shutdown",
            "DefaultDependencies=no",
            "Before=shutdown.target reboot.target halt.target",
            "",
            "[Service]",
            "Type=oneshot",
            "ExecStart=/usr/local/bin/bioaf-shutdown-sync.sh",
            "TimeoutStartSec=300",
            "",
            "[Install]",
            "WantedBy=halt.target reboot.target shutdown.target",
            "SVCEOF",
            "systemctl daemon-reload",
            "systemctl enable bioaf-shutdown-sync.service",
        ]

    # 8. Activate conda env in user's shell
    if env_name and env_name != "base":
        lines += [
            "",
            "# 8. Activate conda environment",
            f"echo 'source /opt/conda/etc/profile.d/conda.sh && conda activate {env_name}' >> {home_dir}/.bashrc",
        ]

    # 9. Generate MOTD
    repo_names = ", ".join(r["display_name"] for r in github_repos) if github_repos else "(none)"
    file_count = len(input_files)
    lines += [
        "",
        "# 9. Generate MOTD",
        "cat > /etc/motd << 'MOTD_EOF'",
        "",
        "=== bioAF Work Node ===",
        "",
        "  Input data:     /data/                    (copied from S3 at boot)",
        f"  Your repos:     {home_dir}/repos/          (cloned from GitHub)",
        "  Output files:   /outputs/                  (synced to S3 on stop)",
        "  Scratch space:  /scratch/                  (LOST on stop)",
        "",
        f"  Environment:    {env_label}",
        f"  Repos:          {repo_names}",
        f"  Input files:    {file_count} file(s)",
        "",
        "MOTD_EOF",
    ]

    # 10. Heartbeat token
    if heartbeat_token:
        lines += [
            "",
            "# 10. Heartbeat token (kept for existing clients; the backend reads reports over SSH)",
            "mkdir -p /etc/bioaf",
            f"echo '{heartbeat_token}' > /etc/bioaf/token",
        ]

    # 11. Ownership
    lines += [
        "",
        "# 11. Final ownership",
        f"chown -R {username}:{username} {home_dir}",
    ]

    return "\n".join(lines)


# EC2 limits raw user data to 16 KB (before base64). The script is sent gzip-compressed, which the
# Ubuntu image's cloud-init decodes; a payload that still does not fit is refused before sending.
EC2_USER_DATA_LIMIT = 16 * 1024


def _host_key_fingerprint(public_key: str | None) -> str | None:
    """OpenSSH SHA256 fingerprint of a public key line (``SHA256:<base64>``), or None."""
    import base64
    import hashlib

    if not public_key:
        return None
    try:
        blob = base64.b64decode(public_key.split()[1])
    except (IndexError, ValueError):
        return None
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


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


def classify_run_instances_error(exc) -> tuple[str, str | None]:
    """(kind, reason) for a RunInstances error: ("refused", reason) when AWS proves nothing was launched,
    ("uncertain", None) otherwise (a server error may have been processed; transport loss is no answer)."""
    from botocore.exceptions import ClientError

    if not isinstance(exc, ClientError):
        return "uncertain", None
    response = getattr(exc, "response", {}) or {}
    code = (response.get("Error") or {}).get("Code", "")
    status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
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
                ],
            )

        return self._aws_config

    def _client(self, service: str):
        """Construct a boto3 client (ambient instance-profile credentials)."""
        import boto3

        cfg = self._aws_config or {}
        return boto3.client(service, region_name=(cfg.get("aws_region") or None))

    async def provision(self, vm_spec: dict) -> VmInfo:
        if self.is_local:
            return self._local_launch_vm(vm_spec)
        from app.adapters.base import provision_first_candidate

        return await provision_first_candidate(self, vm_spec)

    async def delete(self, instance_name: str, zone: str, **kwargs) -> TerminationResult:
        if self.is_local:
            return self._local_terminate_vm(instance_name)
        return await self._ec2_terminate_vm(instance_name, zone, **kwargs)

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

    async def launch_target(self, vm_spec: dict):
        """The deployed subnets a new launch may use, from a fresh read of this deployment's configuration.

        ``aws_work_node_subnets`` (versioned JSON) lists every candidate in index order; index zero must be
        the subnet ``aws_work_node_subnet_id`` names, or the two keys come from different deployments and
        nothing is launched. A deployment from before that output has its one subnet as the only candidate.
        One candidate per availability zone, first wins (zonal idempotency).
        """
        import json

        from app.platform.work_node_inventory import LaunchTarget, Placement

        if self.is_local:
            return LaunchTarget("ec2", "local", "local", (Placement(zone="us-west-1a", subnet_id="local"),))
        cfg = await self.load_config(force=True)
        subnet_id = self._clean(cfg.get("aws_work_node_subnet_id"))
        if not subnet_id or not self._clean(cfg.get("aws_work_node_security_group_id")):
            raise ValidationError("Work-node networking is not deployed. Deploy compute infrastructure first.")
        region = self._clean(cfg.get("aws_region"))
        account = self._clean(cfg.get("aws_account_id"))
        raw = self._clean(cfg.get("aws_work_node_subnets"))
        if not raw:
            return LaunchTarget("ec2", account, region, (Placement(zone=None, subnet_id=subnet_id),))
        refused = ValidationError(
            "This installation's Work Node networking does not match one deployment. "
            "Refresh the compute deployment, then launch again."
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
            or not isinstance(subnets, list)
            or not subnets
            or not all(
                isinstance(s, dict) and isinstance(s.get("id"), str) and isinstance(s.get("availability_zone"), str)
                for s in subnets
            )
            or subnets[0]["id"] != subnet_id
        ):
            raise refused
        placements: list[Placement] = []
        zones: set[str] = set()
        for s in subnets:
            if s["availability_zone"] in zones:
                continue
            zones.add(s["availability_zone"])
            placements.append(Placement(zone=s["availability_zone"], subnet_id=s["id"]))
        return LaunchTarget("ec2", account, region, tuple(placements), network=doc["vpc_id"])

    async def offered_zones(self, vm_spec: dict, target) -> set[str] | None:
        """The candidate zones whose offerings include the requested instance type (one bounded lookup)."""
        if self.is_local:
            return None
        native = vm_spec.get("native_machine_type") or vm_spec.get("ec2_instance_type")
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
        cfg = self._aws_config or {}
        security_group_id = self._clean(cfg.get("aws_work_node_security_group_id"))
        instance_profile = self._clean(cfg.get("aws_work_node_instance_profile"))
        if not placement.subnet_id or not security_group_id:
            raise ValidationError("Work-node networking is not deployed. Deploy compute infrastructure first.")
        session_id = vm_spec.get("session_id", 0)
        user_id = vm_spec.get("user_id", 0)
        instance_type = (
            vm_spec.get("native_machine_type") or vm_spec.get("ec2_instance_type") or vm_spec.get("machine_type")
        )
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
                    "Groups": [security_group_id]
                    + (
                        [vm_spec["backend_sync_security_group"]]
                        if vm_spec.get("sync_route") == "private-v1" and vm_spec.get("backend_sync_security_group")
                        else []
                    ),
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

    async def send_request(self, vm_spec: dict, placement, *, idempotency: str | None):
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
        ec2 = self._client("ec2")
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
            ),
            detail=str(result.get("OwnerId") or ""),
        )

    async def _ec2_terminate_vm(
        self,
        instance_name: str,
        zone: str,
        *,
        session_id: int = 0,
        working_bucket: str = "",
        sync_private_key: str | None = None,
        host_public_key: str | None = None,
        launch_attempt_id: str | None = None,
        sync_route: str | None = None,
        **kwargs,
    ) -> TerminationResult:
        """Save the node's outputs over verified SSH, then terminate it and confirm termination.

        The instance is terminated only after every required transfer succeeded. Unknown state,
        a binding mismatch, missing credentials/bucket/address, an untrusted server or a failed
        transfer keep the instance and report why (``TerminationResult.stop_failure``).
        """
        await self.load_config()
        ec2 = self._client("ec2")
        s3_output_prefix = f"s3://{working_bucket}/sessions/{session_id}/outputs/" if working_bucket else ""

        def kept(reason: str, state: str = "unknown") -> TerminationResult:
            logger.warning("Kept EC2 work node %s (session %s): %s", instance_name, session_id, reason)
            return TerminationResult(
                status=to_service_state(state),
                output_prefix=s3_output_prefix,
                provider_details={"instance_name": instance_name},
                stop_failure=reason,
            )

        inst = await self._describe_instance(ec2, instance_name)
        if inst is _UNKNOWN:
            return kept(STOP_STATE_UNKNOWN)
        if inst is not None:
            state = inst.get("State", {}).get("Name", "")
            if state != "terminated":
                tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
                if session_id and tags.get("bioaf-session") != str(session_id):
                    return kept(STOP_STATE_UNKNOWN)
                if launch_attempt_id and tags.get("bioaf-launch") != launch_attempt_id:
                    return kept(STOP_STATE_UNKNOWN)
                if state == "shutting-down":
                    return kept(STOP_DELETE_UNCONFIRMED, "stopping")
                if state != "running":
                    return kept(STOP_STATE_UNKNOWN)
                if session_id:
                    # Private-route nodes are saved over the peered network (plan 03B).
                    public_ip = (
                        inst.get("PrivateIpAddress") if sync_route == "private-v1" else inst.get("PublicIpAddress")
                    )
                    if not (working_bucket and public_ip and sync_private_key and host_public_key):
                        return kept(STOP_SAVE_FAILED, "running")
                    command = sync_outputs_command(f"aws s3 sync /outputs {s3_output_prefix}")
                    try:
                        status = await run_sync_command(
                            public_ip,
                            sync_private_key=sync_private_key,
                            host_public_key=host_public_key,
                            command=command,
                        )
                    except NodeSyncError as exc:
                        logger.warning("Output sync for EC2 work node %s failed: %s", instance_name, exc)
                        return kept(STOP_SAVE_FAILED, "running")
                    if status != 0:
                        logger.warning("Output sync for EC2 work node %s exited %s", instance_name, status)
                        return kept(STOP_SAVE_FAILED, "running")
                    logger.info("Output sync complete for EC2 work node %s", instance_name)

                if not await self._terminate_and_confirm(ec2, instance_name):
                    return kept(STOP_DELETE_UNCONFIRMED, "running")

        output_files = await self._list_outputs(working_bucket, session_id) if working_bucket and session_id else []
        return TerminationResult(
            status=to_service_state("stopped"),
            output_files=output_files,
            output_prefix=s3_output_prefix,
            provider_details={"instance_name": instance_name, "stopped_at": datetime.now(timezone.utc).isoformat()},
        )

    async def report_vm(
        self,
        instance_name: str,
        zone: str,
        *,
        session_id: int = 0,
        sync_private_key: str | None = None,
        host_public_key: str | None = None,
        launch_attempt_id: str | None = None,
        sync_route: str | None = None,
        timeout: float = 15,
        **kwargs,
    ) -> NodeReportResult:
        """Read the node's report from the instance it was launched as, over its recorded route only.

        ``instance_name`` is the EC2 instance id. A private-route node is read over its peered
        address; an older node keeps its explicitly recorded public route. No fallback is tried.
        """
        if self.is_local:
            return NodeReportResult(outcome=REPORT_UNAVAILABLE)
        try:
            await self.load_config()
            ec2 = self._client("ec2")
        except Exception as exc:
            logger.warning("Work node report for %s: provider unavailable (%s)", instance_name, type(exc).__name__)
            return NodeReportResult(outcome=REPORT_UNAVAILABLE)
        inst = await self._describe_instance(ec2, instance_name)
        if inst is _UNKNOWN:
            return NodeReportResult(outcome=REPORT_UNAVAILABLE)
        if inst is None:
            return NodeReportResult(outcome=REPORT_MISMATCH)
        tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
        if (session_id and tags.get("bioaf-session") != str(session_id)) or (
            launch_attempt_id and tags.get("bioaf-launch") != launch_attempt_id
        ):
            return NodeReportResult(outcome=REPORT_MISMATCH)
        if inst.get("State", {}).get("Name") != "running":
            return NodeReportResult(outcome=REPORT_UNREACHABLE)
        address = inst.get("PrivateIpAddress") if sync_route == "private-v1" else inst.get("PublicIpAddress")
        if not address:
            return NodeReportResult(outcome=REPORT_UNREACHABLE)
        try:
            report = await read_node_report(
                address, sync_private_key=sync_private_key, host_public_key=host_public_key, timeout=timeout
            )
        except NodeSyncError as exc:
            logger.info("Work node report for %s failed: %s", instance_name, type(exc).__name__)
            return NodeReportResult(outcome=report_error_outcome(exc))
        return NodeReportResult(
            outcome=REPORT_REPORTED,
            ssh_policy_status=report.ssh_policy_status,
            transport=report.transport.as_dict() if report.transport else None,
        )

    async def observe_instance(self, binding: dict):
        """One read of the bound instance (InstanceObservation); never raises."""
        from app.platform.work_node_inventory import InstanceObservation

        if self.is_local:
            return InstanceObservation(state="running", external_address="127.0.0.1")
        try:
            await self.load_config()
            ec2 = self._client("ec2")
        except Exception:
            return InstanceObservation(state="unknown")
        inst = await self._describe_instance(ec2, binding["instance_name"])
        if inst is _UNKNOWN:
            return InstanceObservation(state="unknown")
        if inst is None:
            return InstanceObservation(state="absent")
        tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
        recorded_id = binding.get("provider_instance_id")
        matches = (
            (not binding.get("session_id") or tags.get("bioaf-session") == str(binding["session_id"]))
            and (not binding.get("launch_attempt_id") or tags.get("bioaf-launch") == binding["launch_attempt_id"])
            and (not recorded_id or inst.get("InstanceId") == recorded_id)
        )
        state = inst.get("State", {}).get("Name", "")
        mapped = {"pending": "pending", "running": "running", "shutting-down": "stopping", "stopping": "stopping"}
        return InstanceObservation(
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
        return reservations[0]["Instances"][0]

    async def _terminate_and_confirm(self, ec2, instance_id: str) -> bool:
        try:
            await asyncio.to_thread(lambda: ec2.terminate_instances(InstanceIds=[instance_id]))
        except Exception as exc:
            logger.warning("Failed to terminate EC2 work node %s: %s", instance_id, exc)
            return False
        for _ in range(self._delete_poll_attempts):
            inst = await self._describe_instance(ec2, instance_id)
            if inst is None or (inst is not _UNKNOWN and inst.get("State", {}).get("Name") == "terminated"):
                logger.info("Terminated EC2 work node %s", instance_id)
                return True
            await asyncio.sleep(self._delete_poll_interval)
        return False

    async def _list_outputs(self, working_bucket: str, session_id: int) -> list[StoredObject]:
        output_files: list[StoredObject] = []
        try:
            s3 = self._client("s3")
            prefix = f"sessions/{session_id}/"
            paginator = s3.get_paginator("list_objects_v2")
            for page in await asyncio.to_thread(lambda: list(paginator.paginate(Bucket=working_bucket, Prefix=prefix))):
                for obj in page.get("Contents", []):
                    key = obj["Key"]
                    output_files.append(
                        StoredObject(
                            filename=key.split("/")[-1],
                            storage_uri=f"s3://{working_bucket}/{key}",
                            size_bytes=obj.get("Size", 0),
                        )
                    )
        except Exception as e:
            logger.warning("Failed to list output files for session %s: %s", session_id, e)
        return output_files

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

    async def settle_launch(self, requests: list[dict], *, session_id: int):
        """Settle a launch attempt from its recorded RunInstances requests (see LaunchOutcome).

        Refused by AWS: no instance from that request. Otherwise every instance launched with one of the
        attempt's client tokens (all pages, any state) or under an answered instance ID is read. Exactly
        one such instance is the answer; two are a conflict (unknown). DescribeInstances is eventually
        consistent, so an empty read proves nothing while any request is unanswered or was answered with
        an instance it cannot find yet.
        """
        from app.platform.work_node_inventory import LaunchOutcome, ManagedInstance
        from app.platform.work_node_journal import coerce_requests

        live = [r for r in coerce_requests(requests) if r.state != "refused"]
        if not live:
            return LaunchOutcome("none")
        if self.is_local:
            return LaunchOutcome("unknown")
        tokens = [r.idempotency for r in live if r.idempotency]
        answered_ids = [r.instance_id for r in live if r.state == "created" and r.instance_id]
        try:
            await self.load_config()
            ec2 = self._client("ec2")
            found: dict[str, dict] = {}
            if tokens:
                paginator = ec2.get_paginator("describe_instances")
                pages = await asyncio.to_thread(
                    lambda: list(paginator.paginate(Filters=[{"Name": "client-token", "Values": tokens}]))
                )
                for page in pages:
                    for reservation in page.get("Reservations", []):
                        for inst in reservation.get("Instances", []):
                            found[inst["InstanceId"]] = inst
            for iid in answered_ids:
                if iid in found:
                    continue
                inst = await self._describe_instance(ec2, iid)
                if inst is _UNKNOWN:
                    return LaunchOutcome("unknown")
                if inst is not None:
                    found[iid] = inst
        except Exception as exc:
            logger.warning("Could not read the launch of work node %s: %s", session_id, type(exc).__name__)
            return LaunchOutcome("unknown")
        if len(found) > 1:
            logger.warning("Work node %s: %d instances answer one launch; not binding any", session_id, len(found))
            return LaunchOutcome("unknown")
        if len(found) == 1:
            (inst,) = found.values()
            tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
            return LaunchOutcome(
                "created",
                ManagedInstance(
                    name=inst["InstanceId"],
                    session_id=tags.get("bioaf-session"),
                    zone=inst.get("Placement", {}).get("AvailabilityZone"),
                    provider_instance_id=inst["InstanceId"],
                    launch_attempt_id=tags.get("bioaf-launch"),
                    native_type=inst.get("InstanceType"),
                    image_id=inst.get("ImageId"),
                    state=inst.get("State", {}).get("Name"),
                ),
            )
        # Nothing listed: proof only if every live request was answered and none named an instance.
        if any(r.state == "requested" for r in live) or answered_ids:
            return LaunchOutcome("unknown")
        return LaunchOutcome("none")

    async def inventory_instances(self) -> list:
        """Every existing (not terminated) bioAF Work Node instance in the Region, including stopped
        ones whose volumes remain. Raises InventoryUnavailable."""
        from app.platform.work_node_inventory import InventoryUnavailable, ManagedInstance

        if self.is_local:
            return []
        try:
            await self.load_config()
            ec2 = self._client("ec2")
            paginator = ec2.get_paginator("describe_instances")
            filters = [
                {"Name": "tag:bioaf-managed", "Values": ["true"]},
                {
                    "Name": "instance-state-name",
                    "Values": ["pending", "running", "shutting-down", "stopping", "stopped"],
                },
            ]
            pages = await asyncio.to_thread(lambda: list(paginator.paginate(Filters=filters)))
        except Exception as exc:
            raise InventoryUnavailable(type(exc).__name__) from exc
        found = []
        for page in pages:
            for reservation in page.get("Reservations", []):
                for inst in reservation.get("Instances", []):
                    tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
                    found.append(
                        ManagedInstance(
                            name=inst["InstanceId"],
                            session_id=tags.get("bioaf-session"),
                            zone=inst.get("Placement", {}).get("AvailabilityZone") or None,
                            provider_instance_id=inst["InstanceId"],
                            launch_attempt_id=tags.get("bioaf-launch"),
                        )
                    )
        return found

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


class Ec2WorkNodeProvider(Ec2VmInstance, WorkNodeProvider):
    """EC2 work-node adapter: an ``Ec2VmInstance`` exposed under the
    ``WorkNodeProvider`` interface the service layer and registry consume (the
    AWS sibling of ``GCEWorkNodeProvider``)."""

    def capabilities(self) -> ProviderCapabilities:
        """EC2 provides on-demand work-node VMs."""
        return ProviderCapabilities(work_nodes=True)

    async def launch_vm(self, vm_spec: dict) -> VmInfo:
        return await self.provision(vm_spec)

    async def terminate_vm(self, instance_name: str, zone: str, **kwargs) -> TerminationResult:
        return await self.delete(instance_name, zone, **kwargs)

    async def get_vm_status(self, instance_name: str, zone: str) -> VmStatus:
        return await self.inspect(instance_name, zone)

    async def list_vms(self, filters: dict | None = None) -> list[VmStatus]:
        return await self.list_instances(filters)
