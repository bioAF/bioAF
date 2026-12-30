"""GCE work node adapter (ADR-043).

Manages GCE VM instances for SSH-accessible work nodes.
Supports local/mock mode for development and real GCE API for production.
"""

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from app.config import compute_mode_for
from app.settings_contract import ComputeMode, is_simulated
from app.adapters.base import NOT_DISCOVERED, VmInstance, WorkNodeProvider
from app.adapters.capabilities import ProviderCapabilities
from app.adapters.models import (
    StoredObject,
    TerminationResult,
    VmInfo,
    VmStatus,
    to_service_state,
)
from app.exceptions import ValidationError
from app.adapters.storage.gcs import gcs_cli_source, gcs_fetch_command
from app.platform.shell_args import shell_join
from app.adapters.work_nodes.startup import EACH_FILE, StartupTooling, render_startup_script
from app.adapters.credentials.credential_injector import load_gcp_credentials

from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.platform.work_node_evidence import LaunchFacts
    from app.platform.work_node_inventory import Placement, ReportEvidence, ReportIdentities, RequestOutcome
    from app.platform.work_node_journal import LaunchRequest

logger = logging.getLogger("bioaf.adapters.work_nodes.gce")

# How long one candidate request waits for GCE to finish its insert operation before it is uncertain.
INSERT_WAIT_SECONDS = 120
# Seconds between refreshes of an insert operation while it is waited on (each refresh's target is evidence).
INSERT_POLL_INTERVAL = 2.0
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


def _gcs_tags(metadata: dict[str, str]) -> list[str]:
    """gsutil's top-level header options writing ``metadata`` as each object's custom metadata."""
    return [word for k, v in metadata.items() for word in ("-h", f"x-goog-meta-{k}:{v}")]


def _capture_each(scripts_prefix: str, metadata: dict[str, str]) -> str:
    """The per-file copy `find -exec sh -c` runs: each found name is an argument, never re-parsed."""
    copy = shell_join(["gsutil", *_gcs_tags(metadata), "cp", gcs_cli_source(_EACH_FILE), scripts_prefix])
    return f"for f do {copy} || exit 1; done"


def _gcs_commands():
    """The storage BAL's GCS command builder (pure command text; no client or configuration is used)."""
    from app.adapters.storage.gcs import GcsStorageProvider
    from app.settings_contract import ComputeMode

    return GcsStorageProvider(mode=ComputeMode.KUBERNETES)


def _gcs_copy_in(uri: str, dest: str) -> str:
    # A name gsutil cannot represent (`[*?#` in the key, `[*?` in the destination) goes through the
    # adapter's verified JSON API fetch instead, which leaves the destination untouched on any failure.
    return gcs_fetch_command(uri, dest, shell_join(["gsutil", "cp", gcs_cli_source(uri), dest]))


GCE_STARTUP_TOOLING = StartupTooling(
    label="GCS",
    tool="gsutil",
    scheme="gs",
    copy_in=_gcs_copy_in,
    copy_in_version=lambda uri, dest, version: _gcs_commands().cli_copy_in_version_call(uri, dest, version),
    copy_in_version_setup=lambda: _gcs_commands().cli_copy_in_version_setup(),
    sync_out=lambda local, prefix, metadata: shell_join(
        ["gsutil", *_gcs_tags(metadata), "-m", "rsync", "-r", "-e", local, prefix]
    ),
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
        """The VmInstance primitive: request deletion (no save; the Work Node Stop owner saves first)."""
        if self.is_local:
            return _termination_result_from_dict(self._local_terminate_vm(instance_name))
        accepted = await self.delete_instance({"instance_name": instance_name, "zone": zone, **kwargs})
        return TerminationResult(status=to_service_state("stopping" if accepted else "unknown"))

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

    async def launch_discovery(self, vm_spec: dict):
        """The cloud read a launch makes before it locks anything: the configured region's current zones, as
        (project, region, zones), with zones None when they could not be read."""
        if self.is_local:
            return None
        cfg = await self.load_gcp_config(force=True)
        project = vm_spec.get("gcp_project_id") or cfg.get("gcp_project_id", "")
        configured_zone = vm_spec.get("gcp_zone") or cfg.get("gcp_zone", "")
        if not project or not configured_zone:
            return None
        region = configured_zone.rsplit("-", 1)[0]
        return (project, region, await self._region_zones(project, region))

    async def launch_target(self, vm_spec: dict, discovery=NOT_DISCOVERED):
        """The zones a new launch may use: the configured region's zones, in the established order.

        ``discovery`` is what the launch's own earlier ``launch_discovery`` returned (taken before any lock, even
        when it found nothing), so this makes no cloud request; only a caller that took none (``NOT_DISCOVERED``,
        holding no lock) has it read the region. Only zones the region is known to have are candidates: when its
        zones are unknown, only the configured zone is."""
        from app.platform.work_node_inventory import LaunchTarget, Placement

        if self.is_local:
            return LaunchTarget(
                "gce", "local-project", "us-central1", (Placement(zone="us-central1-a"),), simulated=True
            )
        cfg = await self.load_gcp_config(force=True)
        project = vm_spec.get("gcp_project_id") or cfg.get("gcp_project_id", "")
        configured_zone = vm_spec.get("gcp_zone") or cfg.get("gcp_zone", "")
        if not project or not configured_zone:
            raise ValidationError("GCP project or zone not configured")
        region = configured_zone.rsplit("-", 1)[0]
        if discovery is NOT_DISCOVERED:
            discovery = await self.launch_discovery(vm_spec)
        existing = discovery[2] if isinstance(discovery, tuple) and discovery[:2] == (project, region) else None
        if existing is None:
            # The configured zone is the one zone this deployment is known to have; a guessed suffix (us-east1
            # has no -f or -a) is never read or sent to.
            candidates = [configured_zone]
        else:
            candidates = [z for z in (f"{region}-{suffix}" for suffix in GCE_ZONE_SUFFIXES) if z in existing]
            if not candidates:
                raise ValidationError(f"The region {region} has none of the zones Work Nodes launch in")
        zones = tuple(Placement(zone=z) for z in candidates)
        return LaunchTarget(
            "gce",
            project,
            region,
            zones,
            network=vm_spec.get("network") or "default",
            answer_correlation="operation",  # an insert reply names its operation
            answered_by_field="operation",  # verified: the insert operation names exactly the VM
        )

    async def _region_zones(self, project: str, region: str) -> set[str] | None:
        """The region's current zones, as GCE lists them: one attempt bounded at 30 s (the SDK's default retry
        would run for up to 600 s); None when they cannot be read."""

        def read() -> set[str]:
            from google.cloud import compute_v1

            client = compute_v1.RegionsClient(credentials=self._get_gcp_credentials())
            found = client.get(project=project, region=region, timeout=30, retry=None)
            return {str(url).rstrip("/").rsplit("/", 1)[-1] for url in found.zones or []}

        try:
            return await asyncio.to_thread(read)
        except Exception as exc:
            logger.warning("Could not read the zones of %s: %s", region, type(exc).__name__)
            return None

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
            found = client.get(project=project, image=name)
            policy = client.get_iam_policy(project=project, resource=name)
            return found, list(policy.bindings or [])

        try:
            image, bindings = await asyncio.to_thread(read)
        except NotFound:
            return []
        except Exception as exc:
            # The image or its IAM policy cannot be read: unverifiable, never assumed private.
            logger.warning("Could not read the work node image %s: %s", name, type(exc).__name__)
            return None
        from app.platform.vm_image_policy import shared_publicly

        return [
            VmImageFacts(
                image_id=str(image.id),
                name=image.name,
                owned=bool(project_cfg) and project == project_cfg,
                private=not shared_publicly(bindings),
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
        machine_type = vm_spec.get("native_machine_type")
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

    async def send_request(
        self,
        vm_spec: dict,
        placement: "Placement",
        *,
        idempotency: str | None,
        report: "ReportEvidence | None" = None,
    ) -> "RequestOutcome":
        """Insert the VM into ``placement.zone`` and report what GCE's answer proves (RequestOutcome).

        ``report``: an async callback the caller records evidence with as soon as it exists (the insert's own
        operation and every immutable ID an observation names, as an ``uncertain`` RequestOutcome), so a
        cancelled or interrupted wait never loses it.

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
                    # A simulated VM's name is its identity (as on EC2's local mode).
                    provider_instance_id=d["instance_name"],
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
        # Missing evidence is None at this boundary (never ""): the shared verification reads None as not reported.
        operation_ref = str(getattr(operation, "name", None) or "") or None

        def reported(target: str | None) -> ManagedInstance | None:
            """The VM the insert's operation names, kept as the request's evidence on every exit (never verified
            by itself: recovery then requires exactly that VM)."""
            if not target:
                return None
            return ManagedInstance(
                name=instance.name, session_id=str(vm_spec.get("session_id")), zone=zone, provider_instance_id=target
            )

        # Every immutable ID any observation of the operation names, in order (the reply's first, before any
        # polling; then each refresh). Two different IDs are conflicting evidence, wherever they were seen.
        seen: list[str] = []

        async def record() -> None:
            """One write of everything known so far (the operation and every ID seen): an observation's evidence is
            never split across writes, so a cancellation between writes cannot lose part of it."""
            if report is None or not (operation_ref or seen):
                return
            try:
                await report(
                    RequestOutcome(
                        "uncertain",
                        operation=operation_ref,
                        instance=reported(seen[0] if seen else None),
                        reported=tuple(seen),
                    )
                )
            except Exception as exc:  # the final answer is recorded again; nothing is decided from this failure
                logger.warning("Could not record insert evidence of %s: %s", instance.name, type(exc).__name__)

        async def observe(target: str | None, *, first: bool = False) -> None:
            """Record an observation at once when it adds evidence (always for the reply itself)."""
            new = bool(target) and target not in seen
            if new:
                seen.append(str(target))
            if new or first:
                await record()

        await observe(_target_of(operation), first=True)  # the reply: its operation and any ID, in one write

        def poll():
            """One refresh of the operation off the event loop (the SDK's ``done()`` reads GCE)."""
            return bool(operation.done()), _target_of(operation)

        settled = failed = False
        raised = ""
        codes: frozenset[str] = frozenset()
        waited_until = asyncio.get_running_loop().time() + INSERT_WAIT_SECONDS
        while True:
            try:
                done, target = await asyncio.to_thread(poll)
            except Exception as exc:
                raised = type(exc).__name__
                break
            await observe(target)
            if len(seen) > 1:
                logger.warning("Insert of work node %s in %s named two VMs", instance.name, zone)
                return RequestOutcome(
                    "uncertain",
                    operation=operation_ref,
                    detail="target_changed",
                    instance=reported(seen[0]),
                    reported=tuple(seen),
                )
            if done:
                # Finished: judged by the one classifier (any error evidence is a failure, structured-only
                # included; unreadable evidence decides nothing).
                evidence = operation_evidence(operation)
                codes = evidence.codes
                failed = evidence.state == "failed"
                settled = evidence.state == "succeeded"
                if not (failed or settled):
                    raised = f"operation_{evidence.state}"
                break
            if asyncio.get_running_loop().time() >= waited_until:
                raised = "DeadlineExceeded"
                break
            await asyncio.sleep(INSERT_POLL_INTERVAL)
        target_id = seen[0] if seen else None
        if not settled and not failed:
            logger.warning("Insert of work node %s in %s not settled: %s", instance.name, zone, raised)
            return RequestOutcome(
                "uncertain", operation=operation_ref, detail=raised, instance=reported(target_id), reported=tuple(seen)
            )
        if failed:
            detail = ",".join(sorted(codes)) or "error"
            if target_id:
                # A failed insert that names a VM is never a refusal by itself: the reported ID is kept and the
                # request stays outstanding until settlement concludes (no failover). A VM under the name now
                # contradicts the failure outright, and its own immutable ID is evidence too (the same identity
                # reporting as the successful path's lookup).
                found_id = await asyncio.to_thread(_lookup_id, client, project, zone, instance.name)
                if found_id not in (None, False, "") and found_id not in seen:
                    seen.append(str(found_id))
                    if report is not None:
                        await report(RequestOutcome("uncertain", operation=operation_ref, reported=tuple(seen)))
                contradicted = found_id is not False
                logger.warning("Insert of work node %s in %s failed yet names a VM", instance.name, zone)
                return RequestOutcome(
                    "uncertain",
                    operation=operation_ref,
                    detail="contradictory" if contradicted else "failed_naming_vm",
                    instance=reported(target_id),
                    conflict=contradicted,
                    reported=tuple(seen),
                )
            # Only GCE's structured error codes classify a refusal (never the HTTP status or message wording).
            if codes and codes <= _STOCKOUT_CODES:
                return RequestOutcome("refused", reason="capacity", operation=operation_ref, detail=detail)
            if any("QUOTA" in code.upper() for code in codes):
                return RequestOutcome("refused", reason="quota", operation=operation_ref, detail=detail)
            return RequestOutcome("refused", reason="rejected", operation=operation_ref, detail=detail)

        def read():
            return client.get(project=project, zone=zone, instance=instance.name)

        found = None
        try:
            found = await asyncio.to_thread(read)
        except Exception as exc:
            # Created (the operation finished cleanly) but not readable yet: still created; the binding's
            # immutable ID is read again before any action.
            logger.warning("Could not read the instance id of %s: %s", instance.name, type(exc).__name__)
        if found is not None and target_id and str(found.id) != target_id:
            # The VM under the name is not the one this insert made: another attempt's, or a replacement. Both are
            # evidence: the insert's own report of what it made and the VM the lookup read (never discarded).
            logger.warning("Work node %s: the VM under its name is not this insert's target", instance.name)
            other = str(found.id)
            if other not in seen:
                seen.append(other)
                if report is not None:
                    await report(RequestOutcome("uncertain", operation=operation_ref, reported=tuple(seen)))
            return RequestOutcome(
                "uncertain",
                operation=operation_ref,
                detail="target_mismatch",
                instance=reported(target_id),
                conflict=True,
                reported=tuple(seen),
            )
        logger.info("Created GCE instance %s in %s/%s", instance.name, project, zone)
        # The insert operation answers for the VM only when it names it: its target ID is the immutable ID of the
        # VM read under the name. A VM not readable yet is not vouched for: the request stays outstanding with its
        # operation, and recovery verifies the same thing before anything is bound.
        verified = bool(target_id) and found is not None and str(found.id) == target_id
        return RequestOutcome(
            "created",
            instance=ManagedInstance(
                name=instance.name,
                session_id=str(vm_spec.get("session_id")),
                zone=zone,
                # Every immutable ID the reply reported: the VM read under the name, else the one its insert names.
                provider_instance_id=(str(found.id) if found is not None and getattr(found, "id", None) else None)
                or target_id,
                launch_attempt_id=vm_spec.get("launch_attempt_id"),
                native_type=str(getattr(found, "machine_type", "") or instance.machine_type).rsplit("/", 1)[-1],
                state=str(getattr(found, "status", "") or "") or None,
                answered_by=operation_ref if verified else None,
            ),
            operation=operation_ref,
            reported=tuple(seen),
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

    @staticmethod
    def _instance_by_id(client, project: str, zone: str, instance_id: str):
        """The VM in ``zone`` carrying ``instance_id`` under any name, None when none does, _UNKNOWN when
        the listing could not be read completely."""
        from google.cloud import compute_v1

        try:
            request = compute_v1.ListInstancesRequest(project=project, zone=zone, filter=f"id = {int(instance_id)}")
            for found in client.list(request=request):
                if str(getattr(found, "id", "")) == instance_id:
                    return found
            return None
        except Exception:
            return _UNKNOWN

    async def observe_instance(self, binding: dict, *, report=None):
        """One read of the bound VM (InstanceObservation); never raises (``report``: see the BAL)."""
        from app.platform.work_node_inventory import InstanceObservation, foreign_binding

        if foreign_binding(binding, backend="gce", simulated=self.is_local):
            # The row and its journal disagree, or another backend bound it: nothing is read.
            return InstanceObservation(state="unknown")
        if self.is_local:
            return InstanceObservation(state="running", identity_matches=True, external_address="127.0.0.1")
        try:
            from google.cloud import compute_v1

            project = _bound_project(binding)
            if not project:
                # No project recorded for this VM: the configured one is never taken as its (nothing is read).
                return InstanceObservation(state="unknown")
            client = compute_v1.InstancesClient(credentials=self._get_gcp_credentials())
        except Exception:
            return InstanceObservation(state="unknown")
        instance = await asyncio.to_thread(
            self._get_instance, client, project, binding.get("zone") or "", binding["instance_name"]
        )
        if instance is _UNKNOWN:
            return InstanceObservation(state="unknown")
        recorded_id = str(binding.get("provider_instance_id") or "")
        if (
            instance is not None
            and report is not None
            and recorded_id
            and str(getattr(instance, "id", "")) != recorded_id
        ):
            # Another VM under the bound name: its identity is reported before anything else is read.
            await report(str(instance.id))
        if instance is None:
            # GCE's NotFound answers for the recorded name only. Absence is proven only in the recorded project
            # and zone, and only when no VM there carries the recorded immutable ID under any name (a renamed
            # row, or a VM recreated under another name, is never proof the bound VM is gone).
            recorded = str(binding.get("provider_instance_id") or "")
            if not (project and binding.get("zone") and recorded):
                return InstanceObservation(state="absent", absence_proven=False)
            holder = await asyncio.to_thread(self._instance_by_id, client, project, binding.get("zone") or "", recorded)
            if holder is _UNKNOWN or holder is not None:
                if holder is not None:
                    logger.warning("Work node VM %s exists under another name than the recorded one", recorded)
                return InstanceObservation(state="unknown")
            return InstanceObservation(state="absent", absence_proven=True)
        from app.platform.work_node_inventory import target_mismatch

        labels = dict(instance.labels or {})
        interfaces = list(instance.network_interfaces or [])
        facts = {
            "provider": "gce",
            "instance_id": str(instance.id) if getattr(instance, "id", None) else None,
            "labels": labels,
            "zone": getattr(instance, "zone", None) or binding.get("zone"),
            "network": getattr(interfaces[0], "network", None) if interfaces else None,
        }
        why = target_mismatch(binding, **facts)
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
        image_id = None
        if state == "running" and why is None:
            image_id = await asyncio.to_thread(self._boot_image_id, project, binding.get("zone") or "", instance)
            why = target_mismatch(binding, **facts, image_id=image_id, check_image=True)
        if why:
            logger.warning("Work node VM %s is not the recorded target (%s)", binding.get("instance_name"), why)
        matches = why is None
        operations = compute_v1.ZoneOperationsClient(credentials=self._get_gcp_credentials())

        async def found(state: str) -> None:
            if report is not None:
                await report(str(instance.id), deletion=state)  # deletion facts of the bound VM, kept as they are seen

        deletion = await _deletion_state(operations, project, binding.get("zone") or "", str(instance.id), None, found)
        return InstanceObservation(
            deletion=deletion,
            state=state,
            image_id=image_id,
            identity_matches=matches,
            instance_id=str(instance.id),
            external_address=_external_ip(instance),
            internal_address=_internal_ip(instance),
            native_type=str(instance.machine_type or "").rsplit("/", 1)[-1] or None,
            gpu_count=sum(int(getattr(a, "accelerator_count", 0) or 0) for a in accelerators),
            gpu_model=next(
                (str(a.accelerator_type).rstrip("/").rsplit("/", 1)[-1] for a in accelerators if a.accelerator_type),
                None,
            ),
        )

    def output_sync_command(self, prefix_uri: str) -> str:
        """The node-side copy of /outputs to ``prefix_uri`` (``-e``: links are not followed)."""
        return shell_join(["gsutil", "-m", "rsync", "-r", "-e", "/outputs", prefix_uri])

    async def delete_instance(self, binding: dict, *, on_sent=None, report=None) -> bool | None:
        """Request deletion of the bound VM, only while the VM under its name is still the recorded one.
        True accepted, False refused (nothing deleted), None unanswered (it may have been). Another VM's ID met by the
        pre-delete check is passed to ``report`` before the refusal is returned."""
        from app.platform.work_node_inventory import foreign_binding

        if foreign_binding(binding, backend="gce", simulated=self.is_local):
            return False  # never acted on a binding its row and journal disagree on, or another backend's
        from google.cloud import compute_v1

        project = _bound_project(binding)
        if not project:
            return False  # no recorded project: nothing is deleted in the configured one
        zone, name = binding.get("zone") or "", binding["instance_name"]

        sent: list[bool] = []
        answered: list[str] = []
        met: list[str] = []

        def send():
            client = compute_v1.InstancesClient(credentials=self._get_gcp_credentials())
            current = client.get(project=project, zone=zone, instance=name)
            met.append(str(getattr(current, "id", "") or ""))
            if not binding.get("provider_instance_id") or str(current.id) != str(binding["provider_instance_id"]):
                raise RuntimeError("the VM under the name is not the recorded one")
            from google.api_core.exceptions import ClientError as GoogleClientError

            sent.append(True)
            try:
                return client.delete(project=project, zone=zone, instance=name)
            except GoogleClientError:
                answered.append("refused")  # the delete request itself was refused: nothing was deleted
                raise

        try:
            operation = await asyncio.to_thread(send)
        except Exception as exc:
            recorded = str(binding.get("provider_instance_id") or "")
            if report is not None and met and met[0] and recorded and met[0] != recorded:
                await report(met[0])  # the VM the pre-delete check met instead: evidence before the refusal
            logger.warning("Deletion of work node %s was not sent or not accepted: %s", name, type(exc).__name__)
            # Refused before anything was sent, or the delete request itself refused: not deleted. Anything
            # else after the request left (a lost reply) may have deleted it.
            return False if (not sent or answered) else None
        name_of = str(getattr(operation, "name", "") or "")
        if on_sent is not None and name_of:
            await on_sent(name_of)
        try:
            await asyncio.to_thread(operation.result, timeout=120)
            return True
        except Exception as exc:
            # A failed status lookup or a timeout is no answer about the deletion: settled later, from its
            # recorded operation.
            logger.warning("Deletion of work node %s not confirmed by its operation: %s", name, type(exc).__name__)
            return None

    async def settle_deletion(self, binding: dict, *, operation: str | None) -> str:
        """From exactly this deletion's own zone operation (recorded when GCE created it): finished cleanly is
        "accepted", finished with an error is "refused"; still running, another VM's or a non-delete
        operation, or anything unreadable is "unknown"."""
        from app.platform.work_node_inventory import foreign_binding

        if foreign_binding(binding, backend="gce", simulated=self.is_local) or self.is_local or not operation:
            return "unknown"
        recorded = str(binding.get("provider_instance_id") or "")
        project, zone = _bound_project(binding), binding.get("zone") or ""
        name = str(binding.get("instance_name") or "")
        if not (recorded and project and zone and name):
            return "unknown"

        def read() -> str:
            from google.cloud import compute_v1

            operations = compute_v1.ZoneOperationsClient(credentials=self._get_gcp_credentials())
            op = operations.get(project=project, zone=zone, operation=operation)
            if str(getattr(op, "operation_type", "") or "") != "delete":
                return "unknown"  # only this VM's own delete operation is evidence about its deletion
            if not str(getattr(op, "target_link", "") or "").endswith(
                f"/projects/{project}/zones/{zone}/instances/{name}"
            ):
                return "unknown"  # the complete target: this project, zone and VM
            evidence = operation_evidence(op)
            if evidence.target_id != recorded or evidence.state not in ("succeeded", "failed"):
                return "unknown"
            return "refused" if evidence.state == "failed" else "accepted"

        try:
            return await asyncio.to_thread(read)
        except Exception as exc:
            logger.warning("Deletion of work node %s could not be settled: %s", recorded, type(exc).__name__)
            return "unknown"

    async def readiness_failure(self, binding: dict, last_state: str | None) -> tuple[str, str]:
        """Why a bound VM did not become ready, from its zone's operations (failure_reason, message)."""
        from google.cloud import compute_v1

        project = _bound_project(binding)
        if not project:
            from app.adapters.failure_classification import FAILURE_REASON_UNKNOWN

            return (FAILURE_REASON_UNKNOWN, "VM did not start within 5 minutes.")
        terminal = {"stopped": "TERMINATED", "stopping": "STOPPING"}.get(last_state or "")

        def classify():
            client = compute_v1.InstancesClient(credentials=self._get_gcp_credentials())
            return self._classify_vm_failure_from_operations(
                client, project, binding.get("zone") or "", binding["instance_name"], terminal
            )

        return await asyncio.to_thread(classify)

    def _boot_image_id(self, project: str, zone: str, instance) -> str | None:
        """The ID of the image the instance's boot disk was made from, as GCE reports it; None when unread."""
        from google.cloud import compute_v1

        boot = next((d for d in getattr(instance, "disks", None) or [] if d.boot), None)
        if boot is None or not boot.source:
            return None
        try:
            disk = compute_v1.DisksClient(credentials=self._get_gcp_credentials()).get(
                project=project, zone=zone, disk=boot.source.rsplit("/", 1)[-1]
            )
        except Exception as exc:
            logger.warning("Could not read a work node's boot disk: %s", type(exc).__name__)
            return None
        return str(disk.source_image_id) if disk.source_image_id else None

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

    async def offered_zones(self, vm_spec: dict, target) -> set[str] | None:
        """The candidate zones that offer the machine type and, for a GPU choice, its accelerator type (one
        bounded read per zone). None when a read fails: the insert's own refusal is then authoritative."""
        if self.is_local:
            return None
        native = vm_spec.get("native_machine_type")
        accelerator = vm_spec.get("accelerator_type")
        zones = [p.zone for p in target.placements if p.zone]
        if not native or not zones:
            return None

        def read() -> set[str]:
            from google.api_core.exceptions import NotFound
            from google.cloud import compute_v1

            credentials = self._get_gcp_credentials()
            machines = compute_v1.MachineTypesClient(credentials=credentials)
            accelerators = compute_v1.AcceleratorTypesClient(credentials=credentials) if accelerator else None
            offered: set[str] = set()
            for zone in zones:
                try:
                    machines.get(project=target.location, zone=zone, machine_type=native)
                    if accelerators is not None:
                        accelerators.get(project=target.location, zone=zone, accelerator_type=accelerator)
                except NotFound:
                    continue
                offered.add(zone)
            return offered

        try:
            return await asyncio.to_thread(read)
        except Exception as exc:
            logger.warning("Could not read %s offerings: %s", native, type(exc).__name__)
            return None

    async def incompatible_image(self, vm_spec: dict, target) -> str | None:
        """The pinned image against the machine type in every candidate zone: architecture, and the boot
        features the machine family needs (UEFI, gVNIC). An unread fact is ``unverifiable``, never compatible."""
        native = vm_spec.get("native_machine_type")
        parts = str(vm_spec.get("image_uri") or "").split("/")
        zones = [p.zone for p in target.placements if p.zone]
        if self.is_local or not native or not zones or len(parts) < 5 or parts[2:4] != ["global", "images"]:
            return None

        def read():
            from google.cloud import compute_v1

            credentials = self._get_gcp_credentials()
            from google.api_core.exceptions import NotFound

            image = compute_v1.ImagesClient(credentials=credentials).get(project=parts[1], image=parts[4])
            machines = compute_v1.MachineTypesClient(credentials=credentials)
            found = []
            for z in zones:
                try:
                    found.append(machines.get(project=target.location, zone=z, machine_type=native))
                except NotFound:
                    continue  # not offered in this zone: no request goes there, so it is not judged
            return image, found

        try:
            image, machine_types = await asyncio.to_thread(read)
        except Exception as exc:
            logger.warning("Could not read the image or %s for compatibility: %s", native, type(exc).__name__)
            return "unverifiable"
        pinned = vm_spec.get("image_id")
        if pinned and str(getattr(image, "id", "") or "") != str(pinned):
            return "image_replaced"  # the name now holds another image than the one this launch pinned
        if not machine_types:
            return "unverifiable"
        if any(_architecture(image) != _architecture(m) for m in machine_types):
            return "architecture"
        features = {
            str(getattr(f, "type_", getattr(f, "type", "")) or "").upper() for f in (image.guest_os_features or [])
        }
        family = native.split("-", 1)[0].lower()
        missing = _GCE_BOOT_FEATURES.get(family, set()) - features
        return "boot_features" if missing else None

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
        """Every GCE fact about a launch's recorded requests, normalized and undecided (``work_node_evidence``).
        ``inventory``: also every VM labelled for this launch in the recorded project (``with_listing``).

        Per request: the VM under the attempt's name, the request's own insert (by its reference) or the listed
        inserts of exactly this VM dated after its send, and the deletion facts of every VM any of that names (found
        by immutable ID). Each newly observed identity is passed to ``report`` before anything else is read, so an
        interruption at any later read never loses it; a ``report`` that fails stops the read.
        """
        from app.platform.work_node_evidence import LaunchFacts, with_listing
        from app.platform.work_node_journal import coerce_requests

        live = [r for r in coerce_requests(requests) if r.state != "refused"]
        if not live and not inventory:
            return LaunchFacts()
        if self.is_local:
            return LaunchFacts(requests={r.key: "unknown" for r in live}, complete=False)
        from google.cloud import compute_v1

        credentials = self._get_gcp_credentials()
        instances = compute_v1.InstancesClient(credentials=credentials)
        operations = compute_v1.ZoneOperationsClient(credentials=credentials)
        name = f"bioaf-worknode-{session_id}"
        facts: dict[str, object] = {}
        states: dict[str, str] = {}
        for req in live:
            state, found = await _request_facts(instances, operations, req, name, deployment, attempt_id, report)
            states[req.key] = state
            for fact in found:
                facts[fact.id] = _merge_fact(facts.get(fact.id), fact)
        result = LaunchFacts(instances=tuple(facts.values()), requests=states)  # type: ignore[arg-type]
        if not inventory:
            return result
        projects = {r.location for r in live if r.location} | (
            {str(deployment["location"])} if isinstance(deployment, dict) and deployment.get("location") else set()
        )
        if len(projects) != 1:
            # One launch is one recorded project: anything else is not provable (never the configured one).
            return LaunchFacts(instances=result.instances, requests=result.requests, complete=False)
        project = next(iter(projects))

        def list_pages(on_page):
            return self.inventory_instances({"location": project}, session_id=session_id, on_page=on_page)

        return await with_listing(result, list_pages, session_id=session_id, attempt_id=attempt_id, report=report)

    async def inventory_instances(self, deployment: dict | None = None, *, session_id=None, on_page=None) -> list:
        """Every existing bioAF Work Node VM in the project (the recorded ``deployment``'s when given, never then the
        configured one), across all zones (launches fail over between zones), read one page at a time (see the base
        contract for ``session_id`` and ``on_page``). A stopped VM still exists with its disks. Raises
        InventoryUnavailable."""
        from app.platform.work_node_inventory import InventoryUnavailable, ManagedInstance

        if self.is_local:
            return []
        labels = 'labels.bioaf-managed="true"'
        if session_id is not None:
            labels += f' AND labels.bioaf-session="{int(session_id)}"'
        try:
            from google.cloud import compute_v1

            if deployment is not None:
                project = str(deployment.get("location") or "")
            else:
                await self.load_gcp_config()
                project = (self._gcp_config or {}).get("gcp_project_id", "")
            if not project:
                raise InventoryUnavailable("no GCP project recorded or configured")
            client = compute_v1.InstancesClient(credentials=self._get_gcp_credentials())
            request = compute_v1.AggregatedListInstancesRequest(project=project, filter=labels)
            # The pager's construction fetches the first page: off the event loop, like every later page.
            pages = iter(await asyncio.to_thread(client.aggregated_list, request=request))
        except InventoryUnavailable:
            raise
        except Exception as exc:
            raise InventoryUnavailable(type(exc).__name__) from exc
        found = []
        while True:
            try:
                item = await asyncio.to_thread(next, pages, None)
            except Exception as exc:
                raise InventoryUnavailable(type(exc).__name__) from exc
            if item is None:
                return found
            _zone, scoped = item
            records = []
            for instance in getattr(scoped, "instances", None) or []:
                labels_of = dict(instance.labels or {})
                if labels_of.get("bioaf-role") == "image-builder":
                    continue  # positively an image builder; anything unclassified stays for the safety checks
                if session_id is not None and labels_of.get("bioaf-session") != str(session_id):
                    continue
                records.append(
                    ManagedInstance(
                        name=instance.name,
                        session_id=labels_of.get("bioaf-session"),
                        zone=str(getattr(instance, "zone", "") or "").rsplit("/", 1)[-1] or None,
                        provider_instance_id=str(instance.id) if getattr(instance, "id", None) else None,
                        launch_attempt_id=labels_of.get("bioaf-launch"),
                    )
                )
            if on_page is not None:
                await on_page(records)
            found.extend(records)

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


def _target_of(operation) -> str | None:
    """The immutable ID an insert operation names (None when it names none: GCE reports 0 before it knows)."""
    value = str(getattr(operation, "target_id", None) or "")
    return value if value and value != "0" else None


# Machine families whose VMs boot only from images declaring these guest OS features.
_GCE_BOOT_FEATURES: dict[str, set[str]] = {
    family: {"UEFI_COMPATIBLE", "GVNIC"} for family in ("c3", "c3d", "c4", "c4a", "c4d", "n4", "h3", "z3", "a3", "x4")
}


def _architecture(resource) -> str:
    """A GCE image's or machine type's architecture; an unspecified one is x86-64 (GCE's default)."""
    raw = str(getattr(getattr(resource, "architecture", None), "name", getattr(resource, "architecture", "")) or "")
    raw = raw.upper()
    return "X86_64" if raw in ("", "ARCHITECTURE_UNSPECIFIED", "UNDEFINED_ARCHITECTURE") else raw


def _lookup_id(client, project: str, zone: str, name: str):
    """The immutable ID of the VM under ``name`` (a string), False when GCE answers that none exists, None when the
    lookup could not be read."""
    from google.api_core.exceptions import NotFound

    try:
        return str(getattr(client.get(project=project, zone=zone, instance=name), "id", "") or "")
    except NotFound:
        return False
    except Exception:
        return None


async def _deletion_state(operations, project: str, zone: str, iid: str, since: str | None, found=None) -> str:
    """The deletion facts for exactly VM ``iid`` in this project and zone, found by its immutable ID whatever it is
    called now (``work_node_evidence.DELETION_*``). With ``since``, a successful delete counts as proof only when
    dated after it (one dated before is an earlier VM's); without, any successful delete of that unique ID does.

    The history is consumed one operation at a time (pages fetched as needed), and each deletion fact is passed to
    ``found`` (async, given the state) as soon as it is seen: a later page that fails, times out or is cancelled never
    loses a deletion already seen (the read then answers that fact, never a lesser one)."""
    from google.cloud import compute_v1

    from app.platform.work_node_evidence import DELETION_DELETED, DELETION_DELETING, DELETION_NONE, DELETION_UNKNOWN

    where = f"https://www.googleapis.com/compute/v1/projects/{project}/zones/{zone}/instances/"
    query = f'(operationType = "delete") AND (targetId = "{iid}")'
    state = DELETION_NONE
    try:
        pager = await asyncio.to_thread(
            operations.list, request=compute_v1.ListZoneOperationsRequest(project=project, zone=zone, filter=query)
        )
        items = iter(pager)
    except Exception as exc:
        logger.warning("Could not read delete operations of %s in %s: %s", iid, zone, type(exc).__name__)
        return DELETION_UNKNOWN
    while True:
        try:
            op = await asyncio.to_thread(next, items, None)
        except Exception as exc:
            logger.warning("Could not read delete operations of %s in %s: %s", iid, zone, type(exc).__name__)
            return state if state != DELETION_NONE else DELETION_UNKNOWN
        if op is None:
            return state
        evidence = operation_evidence(op)
        if (
            str(getattr(op, "operation_type", "") or "") != "delete"
            or not str(getattr(op, "target_link", "") or "").startswith(where)
            or evidence.target_id != iid
            or evidence.state == "failed"
        ):
            continue
        if evidence.state == "succeeded" and (since is None or _dated_since(op, since)):
            if found is not None:
                await found(DELETION_DELETED)
            return DELETION_DELETED
        if evidence.state == "succeeded" and evidence.at is not None and since is not None:
            try:
                from app.platform.work_node_journal import parse_time

                if parse_time(since) is not None:
                    continue  # dated before the request was sent: an earlier VM's delete
            except (TypeError, ValueError):
                pass
        if state != DELETION_DELETING:
            state = DELETION_DELETING
            if found is not None:
                await found(DELETION_DELETING)


async def _request_facts(instances, operations, req, name: str, deployment, attempt_id, report):
    """One request's facts (its REQUEST_* state and the InstanceFacts its evidence names), each newly observed
    identity reported before the next read."""
    from google.api_core.exceptions import NotFound
    from google.cloud import compute_v1

    from app.platform.work_node_evidence import (
        DELETION_UNKNOWN,
        REQUEST_MADE,
        REQUEST_REFUSED,
        REQUEST_UNKNOWN,
        InstanceFact,
    )

    project = req.location or str((deployment or {}).get("location") or "")
    zone = req.zone or ""
    target = f"https://www.googleapis.com/compute/v1/projects/{project}/zones/{zone}/instances/{name}"
    reported: set[str] = set(req.named_ids)

    async def observed(iid: str | None) -> None:
        if iid and iid not in reported:
            reported.add(iid)
            if report is not None:
                await report(frozenset({(req.key, iid)}))  # a failure stops this read (nothing decided after)

    def read_vm():
        try:
            return instances.get(project=project, zone=zone, instance=name)
        except NotFound:
            return None
        except Exception as exc:
            logger.warning("Could not read VM %s in %s: %s", name, zone, type(exc).__name__)
            return _UNKNOWN

    vm = await asyncio.to_thread(read_vm)
    ours = (
        vm is not None
        and vm is not _UNKNOWN
        and (
            attempt_id is None  # no attempt to compare (a template read): its own insert decides below
            or dict(vm.labels or {}).get("bioaf-launch") in (None, attempt_id)
            or str(vm.id) in req.named_ids
        )
    )
    if ours:
        await observed(str(vm.id))
    complete = vm is not _UNKNOWN
    undated = False
    inserts: list[tuple[str | None, OperationEvidence]] = []

    async def take(op) -> None:
        nonlocal complete, undated
        if req.operation and (str(getattr(op, "name", "") or "") != req.operation or not _is_insert_of(op, target)):
            complete = False  # the operation returned for the reference is not exactly it: foreign evidence
            return
        if not _is_insert_of(op, target):
            return
        evidence = operation_evidence(op)
        if req.operation:
            await observed(evidence.target_id)  # its own operation: every ID it names, whatever its state or date
        if evidence.at is None or _sent(req) is None:
            undated = True  # one time rule (I5): an undated insert decides nothing
            return
        if not _dated_since(op, req.sent_at):
            if req.operation:
                complete = False  # its own reference dated before its send contradicts the reference
            return
        if not req.operation:
            await observed(evidence.target_id)  # a listed insert is this request's once dated after its send
        inserts.append((str(getattr(op, "name", "") or "") or None, evidence))

    # Only the provider calls are guarded: a ``report`` that fails (the evidence was not persisted) always propagates.
    if req.operation:
        try:
            own = await asyncio.to_thread(operations.get, project=project, zone=zone, operation=req.operation)
        except Exception as exc:
            logger.warning("Could not read operation %s in %s: %s", req.operation, zone, type(exc).__name__)
            complete, own = False, None
        if own is not None:
            await take(own)
    else:
        query = f'(operationType = "insert") AND (targetLink = "{target}")'
        try:
            pager = await asyncio.to_thread(
                operations.list,
                request=compute_v1.ListZoneOperationsRequest(project=project, zone=zone, filter=query),
            )
            pages = iter(pager)
        except Exception as exc:
            logger.warning("Could not list insert operations in %s: %s", zone, type(exc).__name__)
            complete, pages = False, iter(())
        while True:
            # One operation at a time (a page is fetched as needed): what earlier pages showed is reported before a
            # later page is read, so a failure, timeout or cancellation there loses nothing.
            try:
                op = await asyncio.to_thread(next, pages, None)
            except Exception as exc:
                logger.warning("Could not read insert operations in %s: %s", zone, type(exc).__name__)
                complete = False
                break
            if op is None:
                break
            await take(op)
    if vm is None and any(e.state == "succeeded" and e.target_id for _, e in inserts):
        # Creation is asynchronous: read once more so the facts are complete before anything is decided.
        vm = await asyncio.to_thread(read_vm)
        complete = complete and vm is not _UNKNOWN
        if vm is not None and vm is not _UNKNOWN:
            ours = True
            await observed(str(vm.id))
    visible_id = str(vm.id) if vm is not None and vm is not _UNKNOWN else None
    candidates = set(reported) | ({visible_id} if visible_id else set())
    deletion: dict[str, str] = {}
    for iid in sorted(candidates):
        # Each ID's deletion facts are reported as soon as they are read, before the next ID's are: a cancellation or
        # a later failure never loses a deletion this read saw.
        async def found(_state: str, iid: str = iid) -> None:
            if report is not None:
                await report(frozenset(), frozenset({iid}))

        deletion[iid] = await _deletion_state(operations, project, zone, iid, req.sent_at, found)
    succeeded = {e.target_id: op_name for op_name, e in inserts if e.state == "succeeded" and e.target_id}
    facts = []
    for iid in sorted(candidates):
        visible = iid == visible_id
        labels = dict(vm.labels or {}) if visible else {}
        facts.append(
            InstanceFact(
                id=iid,
                # A VM is this request's evidence when its own evidence names it: recorded, or named by one of its own
                # inserts (a VM another attempt labelled is reported, never as this request's).
                request_key=req.key if (iid in reported and (not visible or ours or iid in succeeded)) else None,
                tied=iid in succeeded,
                visible=visible,
                deletion=deletion.get(iid, DELETION_UNKNOWN),
                name=name,
                zone=zone,
                session_id=labels.get("bioaf-session") if visible else None,
                launch_attempt_id=labels.get("bioaf-launch") if visible else None,
                answered_by=succeeded.get(iid),
            )
        )
    if not complete or undated or any(e.state not in ("succeeded", "failed") for _, e in inserts):
        return REQUEST_UNKNOWN, facts
    if reported or visible_id:
        return REQUEST_MADE, facts
    if req.operation and inserts and all(e.state == "failed" for _, e in inserts) and not req.conflicting:
        return REQUEST_REFUSED, facts
    return REQUEST_UNKNOWN, facts


def _merge_fact(existing, fact):
    """Two requests' facts about one identity: the most informative reading of each field (never less evidence)."""
    if existing is None:
        return fact
    from dataclasses import replace

    from app.platform.work_node_evidence import DELETION_NONE

    return replace(
        existing,
        request_key=existing.request_key or fact.request_key,
        tied=existing.tied or fact.tied,
        visible=existing.visible or fact.visible,
        deletion=existing.deletion if existing.deletion != DELETION_NONE else fact.deletion,
        answered_by=existing.answered_by or fact.answered_by,
        session_id=existing.session_id or fact.session_id,
        launch_attempt_id=existing.launch_attempt_id or fact.launch_attempt_id,
    )


def _sent(req):
    from app.platform.work_node_journal import parse_time

    try:
        return parse_time(req.sent_at)
    except (TypeError, ValueError):
        return None


def _is_insert_of(op, target_link: str) -> bool:
    """Whether ``op`` is an insert operation of exactly the VM at ``target_link``: the only operation that is
    evidence about a launch request (a missing type or target is no evidence)."""
    return (
        str(getattr(op, "operation_type", "") or "") == "insert"
        and str(getattr(op, "target_link", "") or "") == target_link
    )


@dataclass(frozen=True)
class OperationEvidence:
    """What one GCE zone operation proves, as the one classifier (``operation_evidence``) reads it.

    ``state``: ``pending`` (not done), ``succeeded`` (done, no error evidence at all), ``failed`` (done with any
    error evidence: an ``error.errors`` entry with or without a code, an HTTP status or message), or
    ``inconclusive`` (anything unreadable). ``codes``: GCE's structured error codes. ``target_id``: the immutable
    ID it names (None for none). ``at``: its insert time, None when missing or malformed."""

    state: str
    codes: frozenset[str] = frozenset()
    target_id: str | None = None
    at: datetime | None = None


def operation_evidence(op) -> OperationEvidence:
    """The one reading of a GCE operation, for the initial insert, recovery (insert and delete operations) and
    deletion settlement alike. Missing or contradictory required evidence is ``inconclusive``, never success."""
    try:
        status = getattr(op, "status", None)
        status_name = str(getattr(status, "name", status) or "")
        entries = list(getattr(getattr(op, "error", None), "errors", None) or [])
        codes = frozenset(str(getattr(e, "code", "") or "") for e in entries) - {""}
        http = any(
            getattr(op, field, None)
            for field in ("http_error_status_code", "http_error_message", "error_code", "error_message")
        )
        target = _target_of(op)
        raw = getattr(op, "insert_time", None)
        at = None
        if isinstance(raw, str) and raw:
            try:
                at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
            except ValueError:
                at = None
    except Exception:
        return OperationEvidence("inconclusive")
    if status_name in ("PENDING", "RUNNING"):
        return OperationEvidence("pending", codes, target, at)
    if status_name != "DONE":
        return OperationEvidence("inconclusive", codes, target, at)
    if entries or http:
        return OperationEvidence("failed", codes, target, at)
    return OperationEvidence("succeeded", codes, target, at)


def _dated_since(op, sent_at: str | None) -> bool:
    """Strictly dated after the send: a missing or malformed time (on the operation or the request) is never
    proof that an operation happened after it."""
    from app.platform.work_node_journal import parse_time

    try:
        sent = parse_time(sent_at)
    except (TypeError, ValueError):
        return False
    at = operation_evidence(op).at
    return sent is not None and at is not None and (at - sent).total_seconds() >= -_INSERT_SKEW_SECONDS


# Clock skew allowed between the backend's record of a send and GCE's operation insert time (an operation
# from before this is an earlier attempt's, never this request's answer).
_INSERT_SKEW_SECONDS = 0


def _bound_project(binding: dict) -> str:
    """The project a bound VM lives in: the row's, else the one its launch recorded (``binding_of`` has
    already refused a binding whose recorded projects disagree). Never the configured project."""
    return str(binding.get("location") or binding.get("recorded_location") or "")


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

    async def get_vm_status(self, instance_name: str, zone: str) -> VmStatus:
        return await self.inspect(instance_name, zone)

    async def list_vms(self, filters: dict | None = None) -> list[VmStatus]:
        return await self.list_instances(filters)
