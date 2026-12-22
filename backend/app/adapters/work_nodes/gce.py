"""GCE work node adapter (ADR-043).

Manages GCE VM instances for SSH-accessible work nodes.
Supports local/mock mode for development and real GCE API for production.
"""

import asyncio
import logging
import posixpath
import uuid
from datetime import datetime, timezone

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
from app.adapters.session_status import update_compute_session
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
from app.adapters.storage.gcs import gcs_cli_source, gcs_fetch_command
from app.platform.shell_args import ShellExpr, safe_relative_path, shell_join, shell_word
from app.adapters.credentials.credential_injector import load_gcp_credentials
from app import runtime

logger = logging.getLogger("bioaf.adapters.work_nodes.gce")

# The order a launch tries the configured region's zones in (avoiding -a, often capacity-constrained).
GCE_ZONE_SUFFIXES = ("b", "c", "f", "a")

# In-memory session store for local mode
_local_vms: dict[str, dict] = {}

# Sentinel: the provider could not say whether an instance exists.
_UNKNOWN = object()


def _internal_ip(instance) -> str | None:
    for iface in instance.network_interfaces:
        if getattr(iface, "network_i_p", None):
            return iface.network_i_p
    return None


def _external_ip(instance) -> str | None:
    for iface in instance.network_interfaces:
        for ac in iface.access_configs:
            if ac.nat_i_p:
                return ac.nat_i_p
    return None


_VM_INFO_KEYS = {"instance_name", "status", "zone", "access_url", "created_at"}
_VM_STATUS_KEYS = {"instance_name", "status", "zone", "external_ip", "session_id", "user_id"}


def _vm_info_from_dict(d: dict) -> VmInfo:
    return VmInfo(
        instance_name=d["instance_name"],
        status=to_service_state(d.get("status")),
        zone=d.get("zone"),
        access_url=d.get("access_url"),
        created_at=d.get("created_at"),
        provider_details={k: v for k, v in d.items() if k not in _VM_INFO_KEYS},
    )


def _vm_status_from_dict(d: dict) -> VmStatus:
    return VmStatus(
        instance_name=d["instance_name"],
        status=to_service_state(d.get("status")),
        zone=d.get("zone"),
        external_ip=d.get("external_ip"),
        session_id=d.get("session_id"),
        user_id=d.get("user_id"),
        provider_details={k: v for k, v in d.items() if k not in _VM_STATUS_KEYS},
    )


def _termination_result_from_dict(d: dict) -> TerminationResult:
    return TerminationResult(
        status=to_service_state(d.get("status")),
        output_files=[
            StoredObject(
                filename=o["filename"],
                storage_uri=o.get("gcs_uri", ""),
                size_bytes=o.get("size_bytes"),
            )
            for o in d.get("output_files", [])
        ],
        output_prefix=d.get("gcs_output_prefix", ""),
        provider_details={
            "instance_name": d.get("instance_name"),
            "stopped_at": d.get("stopped_at"),
        },
        stop_failure=d.get("stop_failure"),
    )


# The loop variable `find -exec sh -c '...' sh {} +` binds each found name to.
_EACH_FILE = ShellExpr('"$f"')


def _capture_each(scripts_prefix: str) -> str:
    """The per-file copy `find -exec sh -c` runs: each found name is an argument, never re-parsed."""
    copy = shell_join(["gsutil", "cp", gcs_cli_source(_EACH_FILE), scripts_prefix])
    return f"for f do {copy} || exit 1; done"


def _build_startup_script(vm_spec: dict) -> str:
    """Build the VM startup script from a work node spec.

    The Packer-built image already has conda, sshd, gcsfuse, and system
    packages installed. This script handles user-specific configuration.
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

    # 1b. Account-scoped SSH login policy (plan 03B, D03-5); no global password override.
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

    # 4. Copy input files from GCS
    if input_files:
        lines += [
            "",
            "# 4. Copy input files from GCS",
            "mkdir -p /data",
        ]
        for input_file in input_files:
            # Every operand is one quoted literal (a filename is data, never shell) and the path
            # cannot leave /data. A name gsutil cannot represent (`[*?#` in the key, `[*?` in the
            # destination) goes through the adapter's verified JSON API fetch instead, which
            # leaves the destination untouched on any failure.
            rel_path = safe_relative_path(input_file["relative_path"])
            dest_path = f"/data/{rel_path}"
            fetch = gcs_fetch_command(
                input_file["gcs_uri"],
                dest_path,
                shell_join(["gsutil", "cp", gcs_cli_source(input_file["gcs_uri"]), dest_path]),
            )
            lines.append(
                f"mkdir -p {shell_word(posixpath.dirname(dest_path))} && "
                + fetch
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
            "# Allow bioaf-sync to read /outputs/ and run gsutil",
            "usermod -aG root bioaf-sync 2>/dev/null || true",
        ]

    # 7. Install shutdown sync service (fallback for unclean stops)
    if working_bucket and session_id:
        gcs_output_prefix = f"gs://{working_bucket}/sessions/{session_id}/outputs/"
        gcs_scripts_prefix = f"gs://{working_bucket}/sessions/{session_id}/scripts/"
        lines += [
            "",
            "# 6. Install shutdown sync service",
            "cat > /usr/local/bin/bioaf-shutdown-sync.sh << 'SYNCEOF'",
            "#!/bin/bash",
            'if [ -d /outputs ] && [ "$(ls -A /outputs)" ]; then',
            f"  gsutil -m rsync -r /outputs {gcs_output_prefix}",
            "fi",
            f"find /home -maxdepth 4 "
            r"\( -name '*.ipynb' -o -name '*.Rmd' -o -name '*.R' -o -name '*.py' \) "
            f"-type f "
            f"-exec sh -c {shell_word(_capture_each(gcs_scripts_prefix))} sh {{}} +",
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

    # 7. Activate conda env in user's shell
    if env_name and env_name != "base":
        lines += [
            "",
            "# 6. Activate conda environment",
            f"echo 'source /opt/conda/etc/profile.d/conda.sh && conda activate {env_name}' >> {home_dir}/.bashrc",
        ]

    # 7. Generate MOTD
    repo_names = ", ".join(r["display_name"] for r in github_repos) if github_repos else "(none)"
    file_count = len(input_files)
    lines += [
        "",
        "# 7. Generate MOTD",
        "cat > /etc/motd << 'MOTD_EOF'",
        "",
        "=== bioAF Work Node ===",
        "",
        "  Input data:     /data/                    (copied from GCS at boot)",
        f"  Your repos:     {home_dir}/repos/          (cloned from GitHub)",
        "  Output files:   /outputs/                  (synced to GCS on stop)",
        "  Scratch space:  /scratch/                  (LOST on stop)",
        "",
        f"  Environment:    {env_label}",
        f"  Repos:          {repo_names}",
        f"  Input files:    {file_count} file(s)",
        "",
        "MOTD_EOF",
    ]

    # 8. Heartbeat token
    if heartbeat_token:
        lines += [
            "",
            "# 8. Heartbeat token (kept for existing clients; the backend reads reports over SSH)",
            "mkdir -p /etc/bioaf",
            f"echo '{heartbeat_token}' > /etc/bioaf/token",
        ]

    # 9. Ownership
    lines += [
        "",
        "# 9. Final ownership",
        f"chown -R {username}:{username} {home_dir}",
    ]

    return "\n".join(lines)


class GceVmInstance(VmInstance):
    """GCE VM lifecycle backend (compute_v1), with local mode for development.

    Implements the cloud-neutral VmInstance primitive (provision/delete/inspect/
    list) for GCE, and carries the GCE work-node session orchestration (readiness
    poll, SSH output sync, DB session updates) that the launch/terminate flows
    spawn. ``GCEWorkNodeProvider`` rides on this under the WorkNodeProvider names.
    """

    def __init__(self, session_factory=None, *, mode: ComputeMode | None = None):
        self._mode = compute_mode_for(mode)
        self._session_factory = session_factory
        self._gcp_config: dict | None = None
        # Deletion is confirmed by polling for the instance (seconds between polls, poll count).
        self._delete_poll_interval: float = 5
        self._delete_poll_attempts: int = 24

    @property
    def is_local(self) -> bool:
        return is_simulated(self._mode)

    async def load_config(self, force: bool = False) -> dict:
        """Neutral entrypoint (registry init): delegates to ``load_gcp_config``."""
        return await self.load_gcp_config(force=force)

    async def load_gcp_config(self, force: bool = False) -> dict:
        """Read GCP config from platform_config. Caches the result."""
        if self._gcp_config is not None and not force:
            return self._gcp_config

        if not self._session_factory:
            self._gcp_config = {}
            return self._gcp_config

        async with self._session_factory() as session:
            from app.platform.platform_config_service import PlatformConfigService

            self._gcp_config = await PlatformConfigService.get_many(
                session,
                [
                    "gcp_project_id",
                    "gcp_zone",
                    "gcp_region",
                    "gcp_credential_source",
                    "gcp_service_account_key",
                    "gcp_service_account_email",
                    "gcp_bootstrap_sa_email",
                    "notebook_runner_sa_email",
                    "working_bucket_name",
                ],
            )

        return self._gcp_config

    def _get_gcp_credentials(self):
        """Build GCP credentials via the central credential_injector.

        Greenfield (vm_default) installs route through metadata-server ADC
        with optional bioaf-bootstrap impersonation via gcp_bootstrap_sa_email.
        Legacy installs (service_account_key) keep using the stored JSON key.
        """
        cfg = self._gcp_config or {}
        return load_gcp_credentials(cfg)

    async def provision(self, vm_spec: dict) -> VmInfo:
        d = self._local_launch_vm(vm_spec) if self.is_local else await self._gce_launch_vm(vm_spec)
        return _vm_info_from_dict(d)

    async def delete(self, instance_name: str, zone: str, **kwargs) -> TerminationResult:
        d = (
            self._local_terminate_vm(instance_name)
            if self.is_local
            else await self._gce_terminate_vm(instance_name, zone, **kwargs)
        )
        return _termination_result_from_dict(d)

    async def inspect(self, instance_name: str, zone: str) -> VmStatus:
        d = (
            self._local_get_vm_status(instance_name)
            if self.is_local
            else await self._gce_get_vm_status(instance_name, zone)
        )
        return _vm_status_from_dict(d)

    async def list_instances(self, filters: dict | None = None) -> list[VmStatus]:
        items = self._local_list_vms(filters) if self.is_local else await self._gce_list_vms(filters)
        return [_vm_status_from_dict(d) for d in items]

    async def probe_zone_capacity(self, zones: list[str], machine_type: str = "e2-medium") -> str:
        """Return the first zone with GCE capacity for ``machine_type``.

        Resolves project + credentials internally from a freshly reloaded config
        (the registry singleton may have cached an empty config at startup, before
        setup wrote gcp_project_id), then runs the blocking probe off the event
        loop. Raises AllZonesExhaustedError if every candidate zone is stocked out.
        """
        from app.adapters.work_nodes.gce_capacity import probe_zones

        await self.load_gcp_config(force=True)
        cfg = self._gcp_config or {}
        project_id = cfg.get("gcp_project_id", "")
        credentials = self._get_gcp_credentials()
        return await asyncio.to_thread(
            probe_zones,
            zones=zones,
            project_id=project_id,
            credentials=credentials,
            machine_type=machine_type,
        )

    async def launch_target(self, vm_spec: dict):
        """The zones a new launch may use: the configured zone's region, in the established order."""
        from app.platform.work_node_inventory import LaunchTarget, Placement

        cfg = await self.load_gcp_config(force=True)
        project = vm_spec.get("gcp_project_id") or cfg.get("gcp_project_id", "")
        configured_zone = vm_spec.get("gcp_zone") or cfg.get("gcp_zone", "")
        if not project or not configured_zone:
            raise ValidationError("GCP project or zone not configured")
        region = configured_zone.rsplit("-", 1)[0]
        zones = tuple(Placement(zone=f"{region}-{suffix}") for suffix in GCE_ZONE_SUFFIXES)
        return LaunchTarget("gce", project, region, zones, network=vm_spec.get("network") or "default")

    async def inspect_image(self, reference: dict) -> list | None:
        """The GCE image a launch reference names, as neutral facts (see ``vm_image_policy``).

        GCE boots an image by name, and a name is unique within a project, so this reads the named image
        and reports its immutable ID for the caller to compare with the recorded one. None: unreadable.
        """
        from app.platform.vm_image_policy import VmImageFacts

        if self.is_local:
            return [VmImageFacts(image_id="local-image", name="local", owned=True, private=True, available=True)]
        from google.api_core.exceptions import NotFound
        from google.cloud import compute_v1

        await self.load_gcp_config()
        uri = reference.get("image_uri") or ""
        project_cfg = (self._gcp_config or {}).get("gcp_project_id", "")
        parts = uri.split("/")
        if len(parts) < 5 or parts[0] != "projects" or parts[2:4] != ["global", "images"]:
            logger.warning("Work node image reference %r is not a GCE image URI", uri)
            return []
        project, name = parts[1], parts[4]

        def read():
            client = compute_v1.ImagesClient(credentials=self._get_gcp_credentials())
            return client.get(project=project, image=name)

        try:
            image = await asyncio.to_thread(read)
        except NotFound:
            return []
        except Exception as exc:
            logger.warning("Could not read the work node image %s: %s", name, type(exc).__name__)
            return None
        return [
            VmImageFacts(
                image_id=str(image.id),
                name=image.name,
                owned=bool(project_cfg) and project == project_cfg,
                private=True,
                available=str(image.status) == "READY",
            )
        ]

    # -- GCE API implementations --

    async def _gce_launch_vm(self, vm_spec: dict) -> dict:
        """Create a GCE VM instance for a work node."""
        from google.cloud import compute_v1

        await self.load_gcp_config()
        cfg = self._gcp_config or {}

        project = vm_spec.get("gcp_project_id") or cfg.get("gcp_project_id", "")
        configured_zone = vm_spec.get("gcp_zone") or cfg.get("gcp_zone", "")
        if not project or not configured_zone:
            raise RuntimeError("GCP project or zone not configured")

        # Derive region and build a list of zones to try, avoiding repeated
        # capacity failures in a single zone.
        region = configured_zone.rsplit("-", 1)[0]
        zones_to_try = [f"{region}-{s}" for s in GCE_ZONE_SUFFIXES]

        session_id = vm_spec.get("session_id", 0)
        user_id = vm_spec.get("user_id", 0)
        machine_type = vm_spec.get("machine_type", "n2-standard-4")
        image_uri = vm_spec.get("image_uri", "")

        if not image_uri:
            raise ValidationError("No image_uri provided for work node")

        instance_name = f"bioaf-worknode-{session_id}"

        # Resolve GCE machine type for GPU types
        gce_machine_type = vm_spec.get("gce_machine_type", machine_type)

        boot_disk_gb = vm_spec.get("boot_disk_gb", 100)
        boot_disk_type = vm_spec.get("boot_disk_type", "pd-ssd")

        # The service generated and committed the sync key and host identity before this call;
        # only their public halves (and the node's own host key) are in the spec.
        # Build startup script
        startup_script = _build_startup_script(vm_spec)

        # Service account attached to the work-node VM. The legacy
        # gcp_service_account_email field is now used for bioaf-bootstrap
        # impersonation, NOT for VM identity, so it is intentionally not
        # consulted here.
        sa_email = vm_spec.get("service_account_email") or cfg.get("notebook_runner_sa_email", "")
        if not sa_email:
            raise ValidationError(
                "No service account configured for work node -- set notebook_runner_sa_email in admin settings"
            )

        credentials = self._get_gcp_credentials()
        instances_client = compute_v1.InstancesClient(credentials=credentials)

        # Try creating the VM across zones until one succeeds
        accelerator_type = vm_spec.get("accelerator_type")
        accelerator_count = vm_spec.get("accelerator_count", 1)
        zone = zones_to_try[0]  # default for error reporting

        record = vm_spec.get("record_launch_request")

        async def journal(zone_name: str, state: str) -> None:
            # Each request is recorded before it is sent, then with GCE's answer (plan 03A review).
            if record is not None:
                from app.platform.work_node_inventory import journal_entry

                await record(journal_entry(zone_name, state, zone=zone_name, project=project))

        for try_zone in zones_to_try:
            await journal(try_zone, "requested")
            operation = None
            try:
                instance = compute_v1.Instance()
                instance.name = instance_name
                instance.machine_type = f"zones/{try_zone}/machineTypes/{gce_machine_type}"

                disk = compute_v1.AttachedDisk()
                disk.auto_delete = True
                disk.boot = True
                init_params = compute_v1.AttachedDiskInitializeParams()
                init_params.source_image = image_uri
                init_params.disk_size_gb = boot_disk_gb
                init_params.disk_type = f"zones/{try_zone}/diskTypes/{boot_disk_type}"
                disk.initialize_params = init_params
                instance.disks = [disk]

                network_interface = compute_v1.NetworkInterface()
                # The application VM's own network (plan 03B private sync); "default" otherwise.
                network_interface.network = f"global/networks/{vm_spec.get('network') or 'default'}"
                access_config = compute_v1.AccessConfig()
                access_config.name = "External NAT"
                access_config.type_ = "ONE_TO_ONE_NAT"
                network_interface.access_configs = [access_config]
                instance.network_interfaces = [network_interface]

                if sa_email:
                    sa = compute_v1.ServiceAccount()
                    sa.email = sa_email
                    sa.scopes = ["https://www.googleapis.com/auth/cloud-platform"]
                    instance.service_accounts = [sa]

                tags = compute_v1.Tags()
                tags.items = ["bioaf-work-node"]
                if vm_spec.get("sync_route") == "private-v1" and vm_spec.get("sync_tag"):
                    tags.items.append(vm_spec["sync_tag"])
                instance.tags = tags

                instance.labels = {
                    "bioaf-session": str(session_id),
                    "bioaf-user": str(user_id),
                    "bioaf-managed": "true",
                }
                if vm_spec.get("launch_attempt_id"):
                    instance.labels["bioaf-launch"] = str(vm_spec["launch_attempt_id"])

                metadata = compute_v1.Metadata()
                metadata.items = [
                    compute_v1.Items(key="startup-script", value=startup_script),
                ]
                if vm_spec.get("host_public_key"):
                    # The node's server identity, readable by authorized cloud users with bioAF down.
                    metadata.items.append(
                        compute_v1.Items(key="bioaf-host-public-key", value=vm_spec["host_public_key"])
                    )
                instance.metadata = metadata

                if accelerator_type:
                    accel = compute_v1.AcceleratorConfig()
                    accel.accelerator_type = f"zones/{try_zone}/acceleratorTypes/{accelerator_type}"
                    accel.accelerator_count = accelerator_count
                    instance.guest_accelerators = [accel]
                    scheduling = compute_v1.Scheduling()
                    scheduling.on_host_maintenance = "TERMINATE"
                    instance.scheduling = scheduling

                operation = instances_client.insert(
                    project=project,
                    zone=try_zone,
                    instance_resource=instance,
                )
                # insert() is asynchronous: it returns an accepted operation and
                # a capacity stockout (ZONE_RESOURCE_POOL_EXHAUSTED) only surfaces
                # when the operation is resolved. Resolve it here so the failover
                # loop below can actually advance to the next zone.
                operation.result()
                zone = try_zone
                await journal(try_zone, "created")
                logger.info("Creating GCE instance %s in %s/%s", instance_name, project, zone)
                break
            except Exception as e:
                exhausted = "ZONE_RESOURCE_POOL_EXHAUSTED" in str(e) or "does not have enough resources" in str(e)
                if _finished_with_error(operation):
                    # GCE finished this request's operation with an error: it made no VM. Anything else
                    # (a polling deadline, a failed or lost insert call) stays "requested" and is settled
                    # from the zone's own record (settle_launch).
                    await journal(try_zone, "failed")
                if exhausted:
                    logger.warning("Zone %s exhausted for %s, trying next zone", try_zone, machine_type)
                    continue
                raise
        else:
            # All zones exhausted -- for loop completed without break
            raise ValidationError(
                f"GCP resources unavailable: no {machine_type} capacity in any {region} zone. "
                "Try again later or choose a different machine type."
            )

        # Bind the immutable instance id: a later VM recreated under this name is a different server.
        provider_instance_id = ""
        try:
            provider_instance_id = str(instances_client.get(project=project, zone=zone, instance=instance_name).id)
        except Exception as exc:
            logger.warning("Could not read the instance id of %s: %s", instance_name, exc)

        # Launch background poller
        creds = vm_spec.get("session_credentials", {})
        ssh_username = creds.get("username", "")
        runtime.spawn(
            self._poll_vm_ready(
                session_id,
                instance_name,
                project,
                zone,
                ssh_username,
                organization_id=vm_spec.get("organization_id"),
            ),
            role="work-node-readiness",
        )

        return {
            "instance_name": instance_name,
            "zone": zone,
            "gcp_project_id": project,
            "provider_instance_id": provider_instance_id,
            "status": "starting",
            "access_url": None,
        }

    async def _poll_vm_ready(
        self,
        session_id: int,
        instance_name: str,
        project: str,
        zone: str,
        ssh_username: str = "",
        *,
        organization_id: int | None = None,
    ) -> None:
        """Background: poll for VM running status + external IP, then update DB."""
        try:
            from google.cloud import compute_v1

            credentials = self._get_gcp_credentials()
            instances_client = compute_v1.InstancesClient(credentials=credentials)

            external_ip = None
            last_terminal_status = None
            for _ in range(60):  # up to 5 minutes
                try:
                    instance = instances_client.get(project=project, zone=zone, instance=instance_name)
                    if instance.status == "RUNNING":
                        for iface in instance.network_interfaces:
                            for ac in iface.access_configs:
                                if ac.nat_i_p:
                                    external_ip = ac.nat_i_p
                                    break
                            if external_ip:
                                break
                        if external_ip:
                            break
                    elif instance.status in ("TERMINATED", "STOPPED", "SUSPENDED"):
                        last_terminal_status = instance.status
                        logger.error("VM %s entered %s status", instance_name, instance.status)
                        reason, message = self._classify_vm_failure_from_operations(
                            instances_client, project, zone, instance_name, last_terminal_status
                        )
                        await self._update_session_in_db(
                            organization_id,
                            session_id,
                            status="failed",
                            access_url=None,
                            failure_reason=reason,
                            failure_message=message,
                        )
                        return
                except Exception:
                    pass
                await asyncio.sleep(5)

            if not external_ip:
                logger.error("VM %s not running with external IP after 5 min", instance_name)
                reason, message = self._classify_vm_failure_from_operations(
                    instances_client, project, zone, instance_name, last_terminal_status
                )
                await self._update_session_in_db(
                    organization_id,
                    session_id,
                    status="failed",
                    access_url=None,
                    failure_reason=reason,
                    failure_message=message,
                )
                return

            user_prefix = f"{ssh_username}@" if ssh_username else ""
            access_url = f"ssh://{user_prefix}{external_ip}:22"
            logger.info("VM %s ready at %s", instance_name, external_ip)
            await self._update_session_in_db(organization_id, session_id, status="running", access_url=access_url)

        except Exception as e:
            from app.adapters.failure_classification import FAILURE_REASON_UNKNOWN

            logger.exception("Background poll failed for VM session %s", session_id)
            await self._update_session_in_db(
                organization_id,
                session_id,
                status="failed",
                access_url=None,
                failure_reason=FAILURE_REASON_UNKNOWN,
                failure_message=f"Background poll raised: {e}",
            )

    def _classify_vm_failure_from_operations(
        self,
        instances_client,
        project: str,
        zone: str,
        instance_name: str,
        last_terminal_status: str | None,
    ) -> tuple[str, str]:
        """Query recent zonal operations on `instance_name` and run the latest
        error string through the classifier. Returns (failure_reason,
        failure_message) even when the operations API call fails."""
        from app.adapters.failure_classification import classify_gce_vm_failure, FAILURE_REASON_UNKNOWN

        try:
            from google.cloud import compute_v1

            ops_client = compute_v1.ZoneOperationsClient(credentials=self._get_gcp_credentials())
            filter_expr = f'targetLink eq ".*/instances/{instance_name}"'
            # google-cloud-compute requires positional fields packed into a request object.
            request = compute_v1.ListZoneOperationsRequest(
                project=project,
                zone=zone,
                filter=filter_expr,
                max_results=20,
            )
            ops = list(ops_client.list(request=request))
            for op in ops:
                if op.error and op.error.errors:
                    err = op.error.errors[0]
                    code = getattr(err, "code", "") or ""
                    message = getattr(err, "message", "") or ""
                    combined = f"{code}: {message}" if code else message
                    return classify_gce_vm_failure(combined)
        except Exception:
            logger.exception("Failed to inspect zonal operations for %s/%s/%s", project, zone, instance_name)
        # No operation error found (or API unavailable). If we did see the VM
        # enter a terminal status, surface that; otherwise fall through.
        if last_terminal_status:
            return classify_gce_vm_failure(f"VM entered {last_terminal_status} status")
        return (FAILURE_REASON_UNKNOWN, "VM did not start within 5 minutes.")

    async def _update_session_in_db(
        self,
        organization_id: int | None,
        session_id: int,
        status: str,
        access_url: str | None,
        failure_reason: str | None = None,
        failure_message: str | None = None,
    ) -> None:
        """Record the poll's outcome on the session row (id AND organization; see
        ``app.adapters.session_status``). Failure fields are written only when set."""
        await update_compute_session(
            self._session_factory,
            organization_id=organization_id,
            session_id=session_id,
            status=status,
            access_url=access_url,
            failure_reason=failure_reason,
            failure_message=failure_message,
        )

    async def _gce_terminate_vm(
        self,
        instance_name: str,
        zone: str,
        *,
        gcp_project_id: str = "",
        session_id: int = 0,
        working_bucket: str = "",
        sync_private_key: str | None = None,
        host_public_key: str | None = None,
        provider_instance_id: str | None = None,
        launch_attempt_id: str | None = None,
        sync_route: str | None = None,
        **kwargs,
    ) -> dict:
        """Save the node's outputs over verified SSH, then delete the VM and confirm it is gone.

        The VM is deleted only after every required transfer succeeded. Unknown state, a
        different instance under the recorded name, missing credentials/bucket/address, an
        untrusted server or a failed transfer keep the VM and its disks and report why.
        """
        from google.cloud import compute_v1

        await self.load_gcp_config()
        cfg = self._gcp_config or {}
        project = gcp_project_id or cfg.get("gcp_project_id", "")
        gcs_output_prefix = f"gs://{working_bucket}/sessions/{session_id}/outputs/" if working_bucket else ""

        def kept(reason: str, state: str = "unknown") -> dict:
            logger.warning("Kept work node VM %s (session %s): %s", instance_name, session_id, reason)
            return {
                "instance_name": instance_name,
                "status": state,
                "output_files": [],
                "gcs_output_prefix": gcs_output_prefix,
                "stop_failure": reason,
            }

        credentials = self._get_gcp_credentials()
        instances_client = compute_v1.InstancesClient(credentials=credentials)
        instance = self._get_instance(instances_client, project, zone, instance_name)
        if instance is _UNKNOWN:
            return kept(STOP_STATE_UNKNOWN)
        if instance is not None:
            labels = dict(instance.labels or {})
            if provider_instance_id and str(instance.id) != str(provider_instance_id):
                return kept(STOP_STATE_UNKNOWN)
            if session_id and labels.get("bioaf-session") != str(session_id):
                return kept(STOP_STATE_UNKNOWN)
            if launch_attempt_id and labels.get("bioaf-launch") != launch_attempt_id:
                return kept(STOP_STATE_UNKNOWN)
            if instance.status != "RUNNING":
                return kept(STOP_STATE_UNKNOWN)
            if session_id:
                # Private-route nodes are saved over the internal network (plan 03B); earlier
                # generations keep the public route they were launched with.
                address = _internal_ip(instance) if sync_route == "private-v1" else _external_ip(instance)
                if not (working_bucket and address and sync_private_key and host_public_key):
                    return kept(STOP_SAVE_FAILED, "running")
                command = sync_outputs_command(f"gsutil -m rsync -r /outputs {gcs_output_prefix}")
                try:
                    status = await run_sync_command(
                        address,
                        sync_private_key=sync_private_key,
                        host_public_key=host_public_key,
                        command=command,
                    )
                except NodeSyncError as exc:
                    logger.warning("Output sync for VM %s failed: %s", instance_name, exc)
                    return kept(STOP_SAVE_FAILED, "running")
                if status != 0:
                    logger.warning("Output sync for VM %s exited %s", instance_name, status)
                    return kept(STOP_SAVE_FAILED, "running")
                logger.info("Output sync complete for VM %s", instance_name)

            if not await self._delete_and_confirm(instances_client, project, zone, instance_name):
                return kept(STOP_DELETE_UNCONFIRMED, "running")

        output_files: list[dict] = []
        if working_bucket and session_id:
            try:
                from google.cloud import storage

                storage_client = storage.Client(project=project, credentials=credentials)
                bucket = storage_client.bucket(working_bucket)
                for blob in bucket.list_blobs(prefix=f"sessions/{session_id}/"):
                    output_files.append(
                        {
                            "gcs_uri": f"gs://{working_bucket}/{blob.name}",
                            "size_bytes": blob.size or 0,
                            "filename": blob.name.split("/")[-1],
                        }
                    )
            except Exception as e:
                logger.warning("Failed to list output files for session %s: %s", session_id, e)

        return {
            "instance_name": instance_name,
            "status": "stopped",
            "stopped_at": datetime.now(timezone.utc).isoformat(),
            "output_files": output_files,
            "gcs_output_prefix": gcs_output_prefix,
        }

    async def report_vm(
        self,
        instance_name: str,
        zone: str,
        *,
        gcp_project_id: str = "",
        session_id: int = 0,
        sync_private_key: str | None = None,
        host_public_key: str | None = None,
        provider_instance_id: str | None = None,
        launch_attempt_id: str | None = None,
        sync_route: str | None = None,
        timeout: float = 15,
        **kwargs,
    ) -> NodeReportResult:
        """Read the node's report from the instance it was launched as, over its recorded route only.

        A replaced or missing instance is a mismatch and is not contacted. A private-route node is
        read over its internal address; a failure there is never retried over the public address.
        """
        if self.is_local:
            return NodeReportResult(outcome=REPORT_UNAVAILABLE)
        from google.cloud import compute_v1

        try:
            await self.load_gcp_config()
            project = gcp_project_id or (self._gcp_config or {}).get("gcp_project_id", "")
            instances_client = compute_v1.InstancesClient(credentials=self._get_gcp_credentials())
        except Exception as exc:
            logger.warning("Work node report for %s: provider unavailable (%s)", instance_name, type(exc).__name__)
            return NodeReportResult(outcome=REPORT_UNAVAILABLE)
        instance = await asyncio.to_thread(self._get_instance, instances_client, project, zone, instance_name)
        if instance is _UNKNOWN:
            return NodeReportResult(outcome=REPORT_UNAVAILABLE)
        if instance is None:
            return NodeReportResult(outcome=REPORT_MISMATCH)
        labels = dict(instance.labels or {})
        if (
            (provider_instance_id and str(instance.id) != str(provider_instance_id))
            or (session_id and labels.get("bioaf-session") != str(session_id))
            or (launch_attempt_id and labels.get("bioaf-launch") != launch_attempt_id)
        ):
            return NodeReportResult(outcome=REPORT_MISMATCH)
        if instance.status != "RUNNING":
            return NodeReportResult(outcome=REPORT_UNREACHABLE)
        address = _internal_ip(instance) if sync_route == "private-v1" else _external_ip(instance)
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

    @staticmethod
    def _get_instance(instances_client, project: str, zone: str, instance_name: str):
        """The instance, None when GCE confirms it does not exist, or _UNKNOWN."""
        from google.api_core.exceptions import NotFound

        try:
            return instances_client.get(project=project, zone=zone, instance=instance_name)
        except NotFound:
            return None
        except Exception as exc:
            logger.warning("Could not read VM %s: %s", instance_name, exc)
            return _UNKNOWN

    async def _delete_and_confirm(self, instances_client, project: str, zone: str, instance_name: str) -> bool:
        try:
            operation = instances_client.delete(project=project, zone=zone, instance=instance_name)
            await asyncio.to_thread(operation.result)
        except Exception as exc:
            logger.warning("Failed to delete VM %s: %s", instance_name, exc)
        for _ in range(self._delete_poll_attempts):
            if self._get_instance(instances_client, project, zone, instance_name) is None:
                logger.info("Deleted VM %s", instance_name)
                return True
            await asyncio.sleep(self._delete_poll_interval)
        return False

    async def _gce_get_vm_status(self, instance_name: str, zone: str) -> dict:
        """Query GCE API for VM status."""
        from google.cloud import compute_v1

        await self.load_gcp_config()
        cfg = self._gcp_config or {}
        project = cfg.get("gcp_project_id", "")

        try:
            credentials = self._get_gcp_credentials()
            instances_client = compute_v1.InstancesClient(credentials=credentials)
            instance = instances_client.get(project=project, zone=zone, instance=instance_name)

            external_ip = None
            for iface in instance.network_interfaces:
                for ac in iface.access_configs:
                    if ac.nat_i_p:
                        external_ip = ac.nat_i_p
                        break

            status_map = {
                "RUNNING": "running",
                "STAGING": "starting",
                "PROVISIONING": "starting",
                "STOPPING": "stopping",
                "TERMINATED": "stopped",
                "STOPPED": "stopped",
                "SUSPENDED": "stopped",
            }

            return {
                "instance_name": instance_name,
                "status": status_map.get(instance.status, "unknown"),
                "external_ip": external_ip,
                "zone": zone,
            }
        except Exception:
            return {
                "instance_name": instance_name,
                "status": "unknown",
                "zone": zone,
            }

    async def _gce_list_vms(self, filters: dict | None = None) -> list[dict]:
        """List work node VMs by label."""
        from google.cloud import compute_v1

        await self.load_gcp_config()
        cfg = self._gcp_config or {}
        project = cfg.get("gcp_project_id", "")
        zone = cfg.get("gcp_zone", "")

        try:
            credentials = self._get_gcp_credentials()
            instances_client = compute_v1.InstancesClient(credentials=credentials)

            request = compute_v1.ListInstancesRequest(
                project=project,
                zone=zone,
                filter='labels.bioaf-managed="true"',
            )
            instances = instances_client.list(request=request)

            vms = []
            for instance in instances:
                labels = dict(instance.labels) if instance.labels else {}
                external_ip = None
                for iface in instance.network_interfaces:
                    for ac in iface.access_configs:
                        if ac.nat_i_p:
                            external_ip = ac.nat_i_p
                            break

                vms.append(
                    {
                        "instance_name": instance.name,
                        "status": instance.status.lower(),
                        "external_ip": external_ip,
                        "zone": zone,
                        "session_id": labels.get("bioaf-session", ""),
                        "user_id": labels.get("bioaf-user", ""),
                    }
                )
            return vms
        except Exception:
            logger.exception("Failed to list GCE VMs")
            return []

    async def settle_launch(self, requests: list[dict], *, session_id: int):
        """Settle a launch attempt from its recorded zone requests (see LaunchOutcome).

        Per zone: the VM under the attempt's fixed name is the answer when it exists. Otherwise the
        zone's insert operations for that name decide: all finished with an error, no VM from it; one
        finished cleanly, the VM is read again and bound (it may have been created after the first
        read); one still running, no operation at all, or anything unreadable, unknown.
        """
        from app.platform.work_node_inventory import LaunchOutcome, ManagedInstance
        from app.platform.work_node_journal import coerce_requests

        if not requests:
            return LaunchOutcome("none")
        if self.is_local:
            return LaunchOutcome("unknown")

        def check():
            from google.api_core.exceptions import NotFound
            from google.cloud import compute_v1

            credentials = self._get_gcp_credentials()
            instances = compute_v1.InstancesClient(credentials=credentials)
            operations = compute_v1.ZoneOperationsClient(credentials=credentials)
            name = f"bioaf-worknode-{session_id}"

            def read_vm(project: str, zone: str):
                """The attempt's VM as an outcome, None when GCE says it does not exist. Raises otherwise."""
                try:
                    found = instances.get(project=project, zone=zone, instance=name)
                except NotFound:
                    return None
                labels = dict(found.labels or {})
                return LaunchOutcome(
                    "created",
                    ManagedInstance(
                        name=name,
                        session_id=labels.get("bioaf-session"),
                        zone=zone,
                        provider_instance_id=str(found.id),
                        launch_attempt_id=labels.get("bioaf-launch"),
                    ),
                )

            unknown = False
            for req in coerce_requests(requests):
                if req.state == "refused":
                    continue  # GCE finished this request's operation with an error
                project, zone = req.location or "", req.zone or ""
                try:
                    vm = read_vm(project, zone)
                except Exception as exc:
                    logger.warning("Could not read VM %s in %s: %s", name, zone, type(exc).__name__)
                    unknown = True
                    continue
                if vm is not None:
                    return vm
                target = f"https://www.googleapis.com/compute/v1/projects/{project}/zones/{zone}/instances/{name}"
                query = f'(operationType = "insert") AND (targetLink = "{target}")'
                try:
                    found_ops = list(
                        operations.list(
                            request=compute_v1.ListZoneOperationsRequest(project=project, zone=zone, filter=query)
                        )
                    )
                except Exception as exc:
                    logger.warning("Could not read insert operations in %s: %s", zone, type(exc).__name__)
                    unknown = True
                    continue
                if not found_ops:
                    # No VM and no operation for a request that never got an answer is not proof
                    # that nothing was made (review 5): the outcome stays unknown.
                    unknown = True
                    continue
                if any(str(getattr(op.status, "name", op.status)) != "DONE" for op in found_ops):
                    unknown = True
                    continue
                if any(not op.error for op in found_ops):
                    # An insert finished without an error after the first read: read the VM again so it
                    # is bound, never discarded (creation is asynchronous).
                    try:
                        vm = read_vm(project, zone)
                    except Exception as exc:
                        logger.warning("Could not re-read VM %s in %s: %s", name, zone, type(exc).__name__)
                        unknown = True
                        continue
                    if vm is not None:
                        return vm
                    # Created and since deleted: nothing remains of this request.
                # Every insert for it finished with an error: no VM from this request.
            return LaunchOutcome("unknown") if unknown else LaunchOutcome("none")

        return await asyncio.to_thread(check)

    async def inventory_instances(self) -> list:
        """Every existing bioAF Work Node VM in the project, across all zones (launches fail over
        between zones). A stopped VM still exists with its disks. Raises InventoryUnavailable."""
        from app.platform.work_node_inventory import InventoryUnavailable, ManagedInstance

        if self.is_local:
            return []
        try:
            from google.cloud import compute_v1

            await self.load_gcp_config()
            project = (self._gcp_config or {}).get("gcp_project_id", "")
            if not project:
                raise InventoryUnavailable("no GCP project configured")
            client = compute_v1.InstancesClient(credentials=self._get_gcp_credentials())
            request = compute_v1.AggregatedListInstancesRequest(project=project, filter='labels.bioaf-managed="true"')
            pages = await asyncio.to_thread(lambda: list(client.aggregated_list(request=request)))
        except InventoryUnavailable:
            raise
        except Exception as exc:
            raise InventoryUnavailable(type(exc).__name__) from exc
        found = []
        for _zone, scoped in pages:
            for instance in getattr(scoped, "instances", None) or []:
                labels = dict(instance.labels or {})
                found.append(
                    ManagedInstance(
                        name=instance.name,
                        session_id=labels.get("bioaf-session"),
                        zone=str(getattr(instance, "zone", "") or "").rsplit("/", 1)[-1] or None,
                        provider_instance_id=str(instance.id) if getattr(instance, "id", None) else None,
                        launch_attempt_id=labels.get("bioaf-launch"),
                    )
                )
        return found

    # -- Local mode implementations --

    def _local_launch_vm(self, vm_spec: dict) -> dict:
        instance_name = f"bioaf-worknode-local-{uuid.uuid4().hex[:8]}"
        vm_data = {
            "instance_name": instance_name,
            "status": "running",
            "access_url": "ssh://127.0.0.1:22",
            "zone": "us-central1-a",
            "gcp_project_id": "local-project",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        _local_vms[instance_name] = vm_data
        logger.info("Local mode: launched VM %s", instance_name)
        return vm_data

    def _local_terminate_vm(self, instance_name: str) -> dict:
        if instance_name in _local_vms:
            _local_vms[instance_name]["status"] = "stopped"
            _local_vms[instance_name]["stopped_at"] = datetime.now(timezone.utc).isoformat()
        logger.info("Local mode: terminated VM %s", instance_name)
        return {
            "instance_name": instance_name,
            "status": "stopped",
            "stopped_at": datetime.now(timezone.utc).isoformat(),
            "output_files": [],
            "gcs_output_prefix": "",
        }

    def _local_get_vm_status(self, instance_name: str) -> dict:
        if instance_name in _local_vms:
            return _local_vms[instance_name]
        return {"instance_name": instance_name, "status": "unknown"}

    def _local_list_vms(self, filters: dict | None = None) -> list[dict]:
        return list(_local_vms.values())


def _finished_with_error(operation) -> bool:
    """True only when GCE reports the insert operation done with an error."""
    if operation is None:
        return False
    try:
        return bool(operation.done()) and bool(
            getattr(operation, "error_code", None) or getattr(operation, "error_message", None)
        )
    except Exception:
        return False


class GCEWorkNodeProvider(GceVmInstance, WorkNodeProvider):
    """GCE work-node adapter: a ``GceVmInstance`` exposed under the
    ``WorkNodeProvider`` interface the service layer and registry consume.

    The VM primitive (provision/delete/inspect/list) and the session orchestration
    are inherited from ``GceVmInstance``; this thin layer maps them to the
    work-node method names and declares the work_nodes capability. Stage 6d adds
    the EC2 analog (``Ec2VmInstance`` + an EC2 work-node) behind the same seam.
    """

    def capabilities(self) -> ProviderCapabilities:
        """GCE provides on-demand work-node VMs."""
        return ProviderCapabilities(work_nodes=True)

    async def launch_vm(self, vm_spec: dict) -> VmInfo:
        return await self.provision(vm_spec)

    async def terminate_vm(self, instance_name: str, zone: str, **kwargs) -> TerminationResult:
        return await self.delete(instance_name, zone, **kwargs)

    async def get_vm_status(self, instance_name: str, zone: str) -> VmStatus:
        return await self.inspect(instance_name, zone)

    async def list_vms(self, filters: dict | None = None) -> list[VmStatus]:
        return await self.list_instances(filters)
