"""GCE work node adapter (ADR-043).

Manages GCE VM instances for SSH-accessible work nodes.
Supports local/mock mode for development and real GCE API for production.
"""

import asyncio
import logging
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
from app.adapters.work_nodes.node_ssh import (
    STOP_DELETE_UNCONFIRMED,
    STOP_SAVE_FAILED,
    STOP_STATE_UNKNOWN,
    REPORT_MISMATCH,
    REPORT_REPORTED,
    REPORT_UNAVAILABLE,
    REPORT_UNREACHABLE,
    NodeSyncError,
    read_node_report,
    report_error_outcome,
    run_sync_command,
    sync_outputs_command,
)
from app.exceptions import ValidationError
from app.adapters.storage.gcs import gcs_cli_source, gcs_fetch_command
from app.platform.shell_args import shell_join
from app.adapters.work_nodes.startup import EACH_FILE, StartupTooling, render_startup_script
from app.adapters.credentials.credential_injector import load_gcp_credentials

logger = logging.getLogger("bioaf.adapters.work_nodes.gce")

# How long one candidate request waits for GCE to finish its insert operation before it is uncertain.
INSERT_WAIT_SECONDS = 120
# The insert operation error codes that prove a zone had no capacity for the request.
_STOCKOUT_CODES = {"ZONE_RESOURCE_POOL_EXHAUSTED", "ZONE_RESOURCE_POOL_EXHAUSTED_WITH_DETAILS"}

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
_EACH_FILE = EACH_FILE


def _capture_each(scripts_prefix: str) -> str:
    """The per-file copy `find -exec sh -c` runs: each found name is an argument, never re-parsed."""
    copy = shell_join(["gsutil", "cp", gcs_cli_source(_EACH_FILE), scripts_prefix])
    return f"for f do {copy} || exit 1; done"


def _gcs_copy_in(uri: str, dest: str) -> str:
    # A name gsutil cannot represent (`[*?#` in the key, `[*?` in the destination) goes through the
    # adapter's verified JSON API fetch instead, which leaves the destination untouched on any failure.
    return gcs_fetch_command(uri, dest, shell_join(["gsutil", "cp", gcs_cli_source(uri), dest]))


GCE_STARTUP_TOOLING = StartupTooling(
    label="GCS",
    tool="gsutil",
    scheme="gs",
    copy_in=_gcs_copy_in,
    sync_out=lambda local, prefix: f"gsutil -m rsync -r {local} {prefix}",
    capture_each=_capture_each,
)


def _build_startup_script(vm_spec: dict) -> str:
    """The GCE VM startup script (the shared Work Node sequence with gsutil commands)."""
    return render_startup_script(vm_spec, GCE_STARTUP_TOOLING)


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
            # Nothing to read from: keep what was given (or nothing).
            self._gcp_config = self._gcp_config or {}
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
        if self.is_local:
            return _vm_info_from_dict(self._local_launch_vm(vm_spec))
        from app.adapters.base import provision_first_candidate

        return await provision_first_candidate(self, vm_spec)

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

        if self.is_local:
            return LaunchTarget("gce", "local-project", "us-central1", (Placement(zone="us-central1-a"),))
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

    def _instance_resource(self, vm_spec: dict, zone: str):
        """The compute_v1.Instance one candidate request inserts into ``zone``."""
        from google.cloud import compute_v1

        cfg = self._gcp_config or {}
        session_id = vm_spec.get("session_id", 0)
        image_uri = vm_spec.get("image_uri", "")
        if not image_uri:
            raise ValidationError("No image_uri provided for work node")
        machine_type = (
            vm_spec.get("native_machine_type") or vm_spec.get("gce_machine_type") or vm_spec.get("machine_type")
        )
        # Service account attached to the work-node VM. The legacy gcp_service_account_email field is used for
        # bioaf-bootstrap impersonation, NOT for VM identity, so it is intentionally not consulted here.
        sa_email = vm_spec.get("service_account_email") or cfg.get("notebook_runner_sa_email", "")
        if not sa_email:
            raise ValidationError(
                "No service account configured for work node -- set notebook_runner_sa_email in admin settings"
            )

        instance = compute_v1.Instance()
        instance.name = f"bioaf-worknode-{session_id}"
        instance.machine_type = f"zones/{zone}/machineTypes/{machine_type}"

        disk = compute_v1.AttachedDisk()
        disk.auto_delete = True
        disk.boot = True
        init_params = compute_v1.AttachedDiskInitializeParams()
        init_params.source_image = image_uri
        init_params.disk_size_gb = vm_spec.get("boot_disk_gb", 100)
        init_params.disk_type = f"zones/{zone}/diskTypes/{vm_spec.get('boot_disk_type', 'pd-ssd')}"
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
            "bioaf-user": str(vm_spec.get("user_id", 0)),
            "bioaf-managed": "true",
        }
        if vm_spec.get("launch_attempt_id"):
            instance.labels["bioaf-launch"] = str(vm_spec["launch_attempt_id"])

        metadata = compute_v1.Metadata()
        # The service generated and committed the sync key and host identity before this call;
        # only their public halves (and the node's own host key) are in the spec.
        metadata.items = [compute_v1.Items(key="startup-script", value=_build_startup_script(vm_spec))]
        if vm_spec.get("host_public_key"):
            # The node's server identity, readable by authorized cloud users with bioAF down.
            metadata.items.append(compute_v1.Items(key="bioaf-host-public-key", value=vm_spec["host_public_key"]))
        instance.metadata = metadata

        accelerator_type = vm_spec.get("accelerator_type")
        if accelerator_type:
            accel = compute_v1.AcceleratorConfig()
            accel.accelerator_type = f"zones/{zone}/acceleratorTypes/{accelerator_type}"
            accel.accelerator_count = vm_spec.get("accelerator_count", 1)
            instance.guest_accelerators = [accel]
            scheduling = compute_v1.Scheduling()
            scheduling.on_host_maintenance = "TERMINATE"
            instance.scheduling = scheduling
        return instance

    async def send_request(self, vm_spec: dict, placement, *, idempotency: str | None):
        """Insert the VM into ``placement.zone`` and report what GCE's answer proves (RequestOutcome).

        GCE inserts are asynchronous: only an insert operation GCE reports done with an error proves no VM
        was made (a zone stockout is the capacity refusal). A synchronous 4xx rejection made nothing. A
        timeout, an unavailable service or an operation still running is uncertain, whatever its message
        says. Blocking calls run off the event loop.
        """
        from app.platform.work_node_inventory import ManagedInstance, RequestOutcome

        if self.is_local:
            d = self._local_launch_vm(vm_spec)
            return RequestOutcome(
                "created",
                instance=ManagedInstance(
                    name=d["instance_name"],
                    session_id=str(vm_spec.get("session_id")),
                    zone=d["zone"],
                    launch_attempt_id=vm_spec.get("launch_attempt_id"),
                    state="running",
                ),
                detail="local",
            )
        from google.api_core import exceptions as gexc
        from google.cloud import compute_v1

        await self.load_gcp_config()
        cfg = self._gcp_config or {}
        project = vm_spec.get("gcp_project_id") or cfg.get("gcp_project_id", "")
        zone = placement.zone
        instance = self._instance_resource(vm_spec, zone)
        client = compute_v1.InstancesClient(credentials=self._get_gcp_credentials())

        def insert():
            return client.insert(project=project, zone=zone, instance_resource=instance)

        try:
            operation = await asyncio.to_thread(insert)
        except (gexc.Forbidden, gexc.Unauthorized, gexc.PermissionDenied) as exc:
            return RequestOutcome("refused", reason="permission", detail=type(exc).__name__)
        except (gexc.BadRequest, gexc.NotFound, gexc.Conflict) as exc:
            return RequestOutcome("refused", reason="invalid_configuration", detail=type(exc).__name__)
        except Exception as exc:
            logger.warning("Insert of work node %s in %s unanswered: %s", instance.name, zone, type(exc).__name__)
            return RequestOutcome("uncertain", detail=type(exc).__name__)
        operation_ref = str(getattr(operation, "name", "") or "")
        try:
            await asyncio.to_thread(operation.result, timeout=INSERT_WAIT_SECONDS)
        except Exception as exc:
            if not _finished_with_error(operation):
                logger.warning("Insert of work node %s in %s not settled: %s", instance.name, zone, type(exc).__name__)
                return RequestOutcome("uncertain", operation=operation_ref, detail=type(exc).__name__)
            code = str(getattr(operation, "error_code", "") or "")
            message = str(getattr(operation, "error_message", "") or "")
            if _STOCKOUT_CODES & {code} or "does not have enough resources" in message:
                return RequestOutcome("refused", reason="capacity", operation=operation_ref, detail=code)
            if "QUOTA" in code.upper():
                return RequestOutcome("refused", reason="quota", operation=operation_ref, detail=code)
            return RequestOutcome("refused", reason="rejected", operation=operation_ref, detail=code)

        def read():
            return client.get(project=project, zone=zone, instance=instance.name)

        found = None
        try:
            found = await asyncio.to_thread(read)
        except Exception as exc:
            # Created (the operation finished cleanly) but not readable yet: still created; the binding's
            # immutable ID is read again before any action.
            logger.warning("Could not read the instance id of %s: %s", instance.name, type(exc).__name__)
        logger.info("Created GCE instance %s in %s/%s", instance.name, project, zone)
        return RequestOutcome(
            "created",
            instance=ManagedInstance(
                name=instance.name,
                session_id=str(vm_spec.get("session_id")),
                zone=zone,
                provider_instance_id=str(found.id) if found is not None and getattr(found, "id", None) else None,
                launch_attempt_id=vm_spec.get("launch_attempt_id"),
                native_type=str(getattr(found, "machine_type", "") or instance.machine_type).rsplit("/", 1)[-1],
                state=str(getattr(found, "status", "") or "") or None,
            ),
            operation=operation_ref,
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

    async def observe_instance(self, binding: dict):
        """One read of the bound VM (InstanceObservation); never raises."""
        from app.platform.work_node_inventory import InstanceObservation

        if self.is_local:
            return InstanceObservation(state="running", external_address="127.0.0.1")
        try:
            from google.cloud import compute_v1

            await self.load_gcp_config()
            project = binding.get("location") or (self._gcp_config or {}).get("gcp_project_id", "")
            client = compute_v1.InstancesClient(credentials=self._get_gcp_credentials())
        except Exception:
            return InstanceObservation(state="unknown")
        instance = await asyncio.to_thread(
            self._get_instance, client, project, binding.get("zone") or "", binding["instance_name"]
        )
        if instance is _UNKNOWN:
            return InstanceObservation(state="unknown")
        if instance is None:
            return InstanceObservation(state="absent")
        labels = dict(instance.labels or {})
        recorded_id = binding.get("provider_instance_id")
        matches = (
            (not recorded_id or str(instance.id) == str(recorded_id))
            and (not binding.get("session_id") or labels.get("bioaf-session") == str(binding["session_id"]))
            and (not binding.get("launch_attempt_id") or labels.get("bioaf-launch") == binding["launch_attempt_id"])
        )
        status = str(instance.status)
        state = {
            "PROVISIONING": "pending",
            "STAGING": "pending",
            "RUNNING": "running",
            "STOPPING": "stopping",
            "SUSPENDING": "stopping",
            "TERMINATED": "stopped",
            "STOPPED": "stopped",
            "SUSPENDED": "stopped",
        }.get(status, "unknown")
        accelerators = list(getattr(instance, "guest_accelerators", None) or [])
        return InstanceObservation(
            state=state,
            identity_matches=matches,
            instance_id=str(instance.id),
            external_address=_external_ip(instance),
            internal_address=_internal_ip(instance),
            native_type=str(instance.machine_type or "").rsplit("/", 1)[-1] or None,
            gpu_count=sum(int(getattr(a, "accelerator_count", 0) or 0) for a in accelerators),
        )

    async def readiness_failure(self, binding: dict, last_state: str | None) -> tuple[str, str]:
        """Why a bound VM did not become ready, from its zone's operations (failure_reason, message)."""
        from google.cloud import compute_v1

        project = binding.get("location") or (self._gcp_config or {}).get("gcp_project_id", "")
        terminal = {"stopped": "TERMINATED", "stopping": "STOPPING"}.get(last_state or "")

        def classify():
            client = compute_v1.InstancesClient(credentials=self._get_gcp_credentials())
            return self._classify_vm_failure_from_operations(
                client, project, binding.get("zone") or "", binding["instance_name"], terminal
            )

        return await asyncio.to_thread(classify)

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
