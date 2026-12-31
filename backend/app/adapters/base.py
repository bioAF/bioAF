"""Abstract base classes for the BioAF Adapter Layer (BAL).

Defines provider interfaces for compute, storage, and notebook operations.
All service-layer code depends on these abstractions, never concrete implementations.
"""

from abc import ABC, abstractmethod
from collections.abc import Callable
from collections.abc import Sequence
from typing import TYPE_CHECKING, BinaryIO

from app.adapters.capabilities import CapabilityNotSupported, ProviderCapabilities

if TYPE_CHECKING:
    from app.platform.work_node_evidence import LaunchFacts
    from app.platform.work_node_inventory import (
        LaunchOutcome,
        Placement,
        ReportEvidence,
        ReportIdentities,
        RequestOutcome,
    )
    from app.platform.work_node_journal import LaunchRequest
from app.adapters.job_specs import JobSpec
from app.adapters.task_cleanup import TaskCleanupOutcome, TaskCleanupResult
from app.adapters.models import (
    ClusterComponentResult,
    ConditionalStorageUnsupported,
    CurrentObject,
    ContainerObservation,
    ContainerPresence,
    ExposureObservation,
    NotebookWorkload,
    OwnedIdentity,
    WorkloadRelease,
    ConnectionDescription,
    ConnectionTarget,
    CellxgeneInstance,
    ViewerIdentityRead,
    ViewerObservation,
    ViewerRelease,
    ViewerInventory,
    ViewerWorkload,
    ClusterDetail,
    ClusterMetrics,
    ClusterProbe,
    ClusterStatus,
    CostEstimate,
    JobProgress,
    JobStatus,
    BucketAdminMetrics,
    JobSubmitResult,
    DIGEST_CHUNK_BYTES,
    ObjectDigest,
    ObjectIdentity,
    ObjectObservation,
    ObjectMetadata,
    SessionInfo,
    SessionStatus,
    SignedDownload,
    StorageMetrics,
    StoredObject,
    ObjectVersion,
    ObjectVersionPage,
    VersionDeleteResult,
    StorageStore,
    TerminationResult,
    UploadedPart,
    UploadSessionGrant,
    UploadSessionStatus,
    ServiceState,
    VmInfo,
    VmStatus,
)


# ``launch_target``'s ``discovery`` when the caller took none (it may then read the cloud itself). A launch always
# passes what its own pre-lock ``launch_discovery`` returned, even None, so admission never reads the cloud.
NOT_DISCOVERED: object = object()


class ComputeProvider(ABC):
    """Abstract interface for compute backends (Kubernetes)."""

    def capabilities(self) -> ProviderCapabilities:
        """Declare what this backend can do. Default: nothing.

        A backend that does not override honestly declares every capability
        unsupported. Real adapters override to declare the flags they truly support.
        """
        return ProviderCapabilities()

    async def load_cluster_config(self, force: bool = False) -> dict | None:
        """Optionally pre-load backend config at startup. No-op by default.

        The registry calls this once on every adapter at startup so adapters
        that need eager config (e.g. the K8s adapters reading GKE cluster
        details) get it without the registry sniffing for the method. Backends
        that load config return it as a dict; ``force`` re-reads past any cache.
        """
        return None

    async def reconcile_cluster_components(self) -> list["ClusterComponentResult"]:
        """Bring the installation's in-cluster components to this release and report what was observed.

        Called once by a deploy and by a confirmed infrastructure update, after the compute outputs are recorded,
        never by a launch, preview or sync. Reads the recorded cluster configuration itself. Returns one typed
        result per component this backend manages (none by default: a backend whose platform provides everything
        natively). Shared code decides from the results whether the operation is complete.
        """
        return []

    async def get_regional_quotas(
        self, region: str | None = None, pool: str | None = None, *, resolve_pool_disk_type: bool = False
    ) -> dict | None:
        """Report the region's resource quotas, or None when unknown.

        Keyed by the cloud's own quota identifier (``SSD_TOTAL_GB``, ``CPUS``, ``L-34B43A08``, ...) with
        ``QuotaMetric`` values in each quota's own unit. None means "could not be read": no reader on this
        backend, no credentials, or the cloud call failed. A dimension the reader could not verify is
        absent, never zero.

        ``pool`` names the cluster pool being priced. A reader that can attribute that pool's actual
        resources reports them as each quota's ``pool_usage``; one that cannot leaves it None. With
        ``resolve_pool_disk_type`` a reader may also report the pool's launch disk type as the result's
        ``pool_disk_type`` (``RegionalQuotas``), within the same read and checks.

        Returning None rather than raising is deliberate. The Components page
        calls this on every render, and a backend that cannot answer must
        degrade the preflight to "unverified", never make the page unusable.
        """
        return None

    async def get_task_terminations(
        self, run_id: int, namespace: str = "", *, launch_id: str | None = None
    ) -> list | None:
        """How a run's task containers died, or None when unknowable.

        None means the backend could not be asked, which is distinct from "nothing
        died" and callers must treat it so.
        """
        return None

    async def get_task_scheduling(
        self, run_id: int, namespace: str = "", *, launch_id: str | None = None
    ) -> dict | None:
        """Whether a run's task pods can be placed, or None when unknowable.

        None is not "fine": it means the backend could not be asked, and callers
        must not act on it. Backends with no notion of pod scheduling return None.
        """
        return None

    async def launch_job_running(
        self, run_id: int, *, namespace: str | None, job_id: str, job_uid: str | None
    ) -> bool | None:
        """Whether a launch's Job exists and has not ended; None when unknown or not applicable."""
        return None

    def task_cleanup_supported(self) -> bool:
        """Whether this backend removes a finished launch's leftover task workloads here."""
        return False

    async def clean_up_task_pods(
        self,
        run_id: int,
        *,
        namespace: str | None,
        launch_id: str,
        job_id: str,
        job_uid: str | None,
        evidence_recorded: frozenset[str] = frozenset(),
        delete_tasks: bool = True,
        start_at: int = 0,
        max_deletes: int = 50,
        deadline_seconds: float = 20.0,
    ) -> TaskCleanupResult:
        """Remove a finished launch's leftover task workloads, bounded per call.

        ``evidence_recorded`` holds ``"<workload uid>/<container>"`` for each recorded termination: a
        terminated workload with an ended container not listed is kept, so its only evidence is never
        removed first. ``delete_tasks=False`` only reports. ``start_at`` rotates the order of tries.
        """
        return TaskCleanupResult(TaskCleanupOutcome.UNSUPPORTED)

    @abstractmethod
    async def submit_job(self, job_spec: JobSpec) -> JobSubmitResult:
        """Submit a pipeline job: a catalog Nextflow run or a custom container command."""

    @abstractmethod
    async def cancel_job(
        self,
        job_id: str,
        *,
        run_id: int | None = None,
        namespace: str | None = None,
        job_uid: str | None = None,
        launch_id: str | None = None,
    ) -> JobStatus:
        """Cancel a running or queued job. Returns the resulting JobStatus.

        With the run's identity, only a job proven to be that launch's is cancelled.
        """

    @abstractmethod
    async def get_job_status(
        self,
        job_id: str,
        *,
        run_id: int | None = None,
        namespace: str | None = None,
        job_uid: str | None = None,
        launch_id: str | None = None,
    ) -> JobStatus:
        """Get normalized job status: queued, running, completed, failed, cancelled.

        With the run's identity, a job of another launch under the same name is refused.
        """

    @abstractmethod
    async def list_jobs(self, filters: dict | None = None) -> list[JobStatus]:
        """List jobs with optional filtering."""

    @abstractmethod
    async def get_job_logs(
        self,
        job_id: str,
        *,
        run_id: int | None = None,
        namespace: str | None = None,
        job_uid: str | None = None,
        launch_id: str | None = None,
    ) -> str:
        """Retrieve stdout/stderr for a job.

        ``run_id``, ``namespace`` and ``job_uid`` are the run's recorded identity: when given, a
        backend reads only a workload and a saved log it can prove belong to that launch.
        """

    @abstractmethod
    async def get_cluster_status(self) -> ClusterStatus:
        """Get cluster status: node count, capacity, queue depth, health."""

    @abstractmethod
    async def get_cluster_metrics(self) -> ClusterMetrics:
        """Get cluster metrics: CPU, memory, cost rate."""

    async def get_cluster_detail(self) -> ClusterDetail:
        """Cluster name/status/node-count plus per-pool detail, status pre-mapped.

        Richer than ``get_cluster_status`` and used by the stack-status view.
        Backends without a managed control plane do not implement it;
        the default raises so callers fall back (the stack view reports no
        cluster). Non-abstract so the interface can grow without a flag day.
        """
        raise NotImplementedError

    # -- Cluster lifecycle management (orphan scan / recovery / teardown) ------
    #
    # Look up, probe, and DELETE clusters by (project/account, location, name).
    # Used by orphaned-resource cleanup; the managed-control-plane SDK lives in
    # the adapter. Backends without a managed control plane raise.

    async def list_cluster_names(self, project_id: str, location: str) -> list[str]:
        """Names of all clusters under ``(project_id, location)``."""
        raise NotImplementedError

    async def probe_cluster(self, project_id: str, location: str, cluster_name: str) -> ClusterProbe:
        """Probe one named cluster's liveness + connection info (for adoption).

        Returns ``ClusterProbe(state="NOT_FOUND")`` only when the provider reports the cluster
        does not exist at ``location``, and ``state="UNVERIFIED"`` when the probe itself failed
        (denied, unavailable): that is not evidence the cluster is gone.
        """
        raise NotImplementedError

    async def delete_cluster(self, project_id: str, location: str, cluster_name: str) -> None:
        """Delete a cluster by name. DESTRUCTIVE and irreversible."""
        raise NotImplementedError

    @abstractmethod
    async def get_cost_estimate(self, job_spec: dict) -> CostEstimate:
        """Estimate cost for a job spec."""

    @abstractmethod
    async def get_job_progress(
        self, job_id: str, *, expected: ObjectIdentity | None = None, launch_id: str | None = None
    ) -> JobProgress:
        """Get normalized progress for a running job (percent_complete + processes).

        ``expected`` names the exact retained trace version this launch recorded; a backend then
        reads exactly that version or reports no progress.
        """

    @abstractmethod
    async def get_connection_command(self, job_id: str) -> str:
        """Get kubectl exec/SSH command for direct access to a running job."""

    def connection_setup_guide(self) -> str:
        """First-time client setup instructions to accompany a connection command.

        Cloud/compute-specific (a GKE cluster needs gcloud + kubectl creds; an EKS
        cluster needs aws). The Kubernetes backends implement it.
        """
        raise NotImplementedError

    async def describe_connection(self, target: ConnectionTarget) -> ConnectionDescription:
        """Verified terminal instructions for ``target``, checked against the live provider.

        Backends without a live resolver report ``ssh_exec`` unsupported; a formatted command
        string alone is not evidence that the workload exists or is reachable.
        """
        raise CapabilityNotSupported("ssh_exec")

    def connection_reference(self, target: ConnectionTarget) -> ConnectionTarget:
        """``target`` with this backend's launch defaults filled in (no provider I/O).

        Used for database-only listings; it is not evidence that the workload is live.
        """
        raise CapabilityNotSupported("ssh_exec")

    async def persist_job_logs(
        self,
        job_id: str,
        *,
        run_id: int | None = None,
        namespace: str | None = None,
        job_uid: str | None = None,
        launch_id: str | None = None,
    ) -> bool:
        """Persist job logs to durable storage before the pod is cleaned up.

        Returns True if logs were successfully persisted. Default
        implementation is a no-op for backends that don't need it.
        """
        return False

    async def get_job_report(
        self, job_id: str, *, expected: ObjectIdentity | None = None, launch_id: str | None = None
    ) -> str:
        """Return an HTML run report for a job, or '' if the backend has none.

        Gated by the ``job_report`` capability. Backends that produce a report
        artifact (e.g. the Nextflow HTML report on Kubernetes) override this;
        backends without one inherit the empty-string default rather than
        raising, so callers can invoke it on the interface unconditionally.
        """
        return ""


class StorageProvider(ABC):
    """Abstract interface for storage backends (GCS, S3)."""

    def capabilities(self) -> ProviderCapabilities:
        """Declare what this backend can do. Default: nothing (see ComputeProvider)."""
        return ProviderCapabilities()

    @abstractmethod
    async def collect_outputs(self, output_uri: str, pipeline_run: dict) -> list[StoredObject]:
        """List the objects under a run's output directory URI (discovery; nothing is copied).

        ``output_uri`` is the run's authorized location (``RunOutputLocationService``), never a
        filesystem path; each returned ``storage_uri`` reads back the object's bytes.
        """

    @abstractmethod
    async def get_storage_metrics(self) -> StorageMetrics:
        """Get storage usage and cost metrics."""

    # -- Object-store interface (Phase 3) -------------------------------------
    #
    # These operate on opaque storage URIs (``gs://...`` or ``s3://...``). Callers never construct a backend client. The default
    # implementations raise NotImplementedError so a new backend must override
    # each one. They are not @abstractmethod
    # so the interface can grow without a flag-day break of every subclass.

    async def resolve_uri(self, store: StorageStore, key: str) -> str:
        """Resolve a logical store + key to a concrete storage URI for writes.

        e.g. ``(StorageStore.INGEST, "uploads/x.fastq") -> gs://<ingest>/uploads/x.fastq``.
        The bucket/export behind each store comes from platform config, so
        callers never name a bucket.
        """
        raise NotImplementedError

    def build_uri(self, bucket: str, key: str) -> str:
        """Mint a backend URI from an explicit container + key.

        The scheme-neutral counterpart to ``resolve_uri``: use it when the
        container (bucket) is a runtime value (a backup bucket, an event's source
        bucket) rather than one of the logical StorageStores. GCS -> ``gs://...``,
        S3 -> ``s3://...``. A pure string transform with no I/O, so it is sync;
        this is what lets callers stop hardcoding the ``gs://`` scheme.
        """
        raise NotImplementedError

    def parse_uri(self, uri: str) -> tuple[str, str]:
        """Split a backend URI into (container, key). Inverse of ``build_uri``.

        ``gs://bucket/a/b.txt -> ("bucket", "a/b.txt")``. Raises ValidationError
        if ``uri`` is not a URI this backend recognizes.
        """
        raise NotImplementedError

    # -- Container-side CLI staging (Leak 2 drain) ----------------------------
    #
    # These mint SHELL COMMAND STRINGS for a remote pipeline container to stage
    # data via the backend's own CLI (the container has no Python adapter). They
    # are how the service layer stops hardcoding ``gsutil`` / ``gcloud`` /
    # ``aws s3``: the cloud-specific CLI tokens live here in adapters/, selected by
    # the storage backend. GCS -> ``gcloud storage`` / ``gcloud auth ...``; S3 ->
    # ``aws s3``.
    #
    # Operands are data: each URI or path a caller passes becomes exactly one
    # literal argument (``app.platform.shell_args``), so a filename can never run a
    # command, become an option, or (on GCS) select other objects as a pattern. A
    # URI must be this backend's scheme and a local path absolute. A caller that
    # needs a runtime value (a loop variable) passes a ``ShellExpr`` it wrote itself.

    def cli_auth_command(self, key_file: str) -> str:
        """Shell command to authenticate this backend's CLI from a mounted key file.

        GCS -> ``gcloud auth activate-service-account --key-file=<key_file> ...``.
        Backends that authenticate ambiently (S3 instance profile/IRSA)
        return ``""`` (no auth step needed).
        """
        raise NotImplementedError

    def cli_copy_in(self, uri: str, local_path: str) -> str:
        """Shell command to copy a single object ``uri`` to ``local_path`` in a container."""
        raise NotImplementedError

    def cli_copy_in_version(self, uri: str, local_path: str, version: str) -> str:
        """Shell command to copy exactly ``version`` of object ``uri`` (an ``ObjectIdentity.version``)
        to ``local_path``; it fails, never falls back, when that version cannot be read."""
        raise NotImplementedError

    def cli_copy_in_version_setup(self) -> str:
        """Shell lines a script renders once before any ``cli_copy_in_version_call`` (shared helpers, so a
        script staging many objects repeats only the short call). Empty when none is needed."""
        return ""

    def cli_copy_in_version_call(self, uri: str, local_path: str, version: str) -> str:
        """``cli_copy_in_version`` for a script that rendered ``cli_copy_in_version_setup`` once."""
        return self.cli_copy_in_version(uri, local_path, version)

    def cli_copy_out(self, local_path: str, uri: str) -> str:
        """Shell command to recursively copy ``local_path`` to a bucket ``uri`` in a container."""
        raise NotImplementedError

    def cli_upload_stdin(self, uri: str, size_bytes: int) -> str:
        """Shell command that stores its standard input (exactly ``size_bytes``) as the object ``uri``."""
        raise NotImplementedError

    def cli_copy_out_file(self, local_path: str, uri: str) -> str:
        """Shell command to copy a SINGLE local file ``local_path`` to object ``uri``.

        The single-file counterpart of ``cli_copy_in`` (and the non-recursive
        sibling of ``cli_copy_out``). GCS -> ``gcloud storage cp``; S3 -> ``aws s3
        cp``. Used to capture individual session script/output files.
        """
        raise NotImplementedError

    def cli_copy_out_contents(self, local_dir: str, uri: str) -> str:
        """Shell command to copy the CONTENTS of directory ``local_dir`` under prefix ``uri``.

        The counterpart of ``cli_copy_out`` that does not nest the directory itself (what a
        ``dir/*`` glob used to mean in callers). GCS -> ``gcloud storage cp -r dir/*``; S3 ->
        ``aws s3 cp --recursive dir``.
        """
        raise NotImplementedError

    def sync_in_command(self, remote_prefix: str, local_dir: str) -> list[str]:
        """Shell command (argv) to recursively sync ``remote_prefix`` -> ``local_dir``.

        The directory-mirror counterpart to ``cli_copy_in`` (single object). Run in
        a stage-in init container. GCS -> ``gsutil -m rsync -r`` (tolerant of an
        empty/missing prefix); S3 -> ``aws s3 sync``.
        """
        raise NotImplementedError

    def home_restore_shell(
        self, remote_prefix: str, local_dir: str, state_file: str, *, exclude: tuple[str, ...] = ()
    ) -> str:
        """Shell that restores ``remote_prefix`` -> ``local_dir`` and records the outcome in ``state_file``.

        Always exits 0 (a restore never fails the Pod, as before). ``state_file`` ends up holding
        ``complete`` (restored), ``empty`` (the prefix holds nothing: a valid first home) or ``failed``
        (denied, partial or unknown). Only a positive answer from the storage CLI counts as empty.
        """
        raise NotImplementedError

    def in_pod_listing_shell(self, prefix: str) -> str | None:
        """A shell that lists ``prefix`` from inside a staging container, or None to list through this
        adapter instead (``list_objects``). One discovery contract for every backend."""
        return None

    def in_pod_listing_result(self, output: str, *, exited_cleanly: bool) -> tuple[bool, list[dict]]:
        """(complete, files) from that shell's output; an empty prefix is complete, a denial is not."""
        raise NotImplementedError

    def sync_out_command(self, local_dir: str, remote_prefix: str, *, exclude: tuple[str, ...] = ()) -> list[str]:
        """Shell command (argv) to recursively sync ``local_dir`` -> ``remote_prefix``.

        ``exclude``: exact relative paths that are never copied (credentials injected at launch).

        The directory-mirror counterpart to ``cli_copy_out``. Run at session
        shutdown to persist a home/outputs dir. GCS -> ``gsutil -m rsync -r``;
        S3 -> ``aws s3 sync``.
        """
        raise NotImplementedError

    def staging_image(self) -> str:
        """Container image whose CLI stages data for this backend (CopyStager).

        The init/sidecar containers that run ``cli_copy_in`` / ``cli_copy_out``
        need an image that ships the backend's CLI. GCS -> ``google/cloud-sdk:slim``
        (gsutil/gcloud); S3 -> ``amazon/aws-cli``. Lives here so the
        k8s adapters stop hardcoding the cloud's staging image.
        """
        raise NotImplementedError

    def pipeline_runtime_layer(self) -> str:
        """Dockerfile instructions that give a conda pipeline Environment image this backend's storage CLI.

        A Custom Pipeline Job saves ``/outputs`` with ``cli_copy_out_contents``, run in the Environment
        image itself, so the image needs the CLI those commands name, installed outside the user's conda
        environment. The conda Dockerfile renderer inserts this once, after the pinned Miniconda
        ``FROM`` and before the user's environment is created. GCS -> the Google Cloud CLI from Google's
        signed apt repository; S3 -> the AWS CLI copied from the pinned staging image.

        Fixed, trusted text for the pinned pipeline base: it takes no user text, credentials, bucket or
        deployment setting, and has no side effects. Ends with a newline.
        """
        raise NotImplementedError

    def input_mount_spec(
        self, *, name: str, bucket: str, mount_path: str, key_prefix: str = ""
    ) -> tuple[dict, dict, dict]:
        """Read-only object FUSE mount for INPUTS only (ReadOnlyInputMount seam).

        Returns ``(volume, volume_mount, pod_annotations)`` for a pod that streams
        objects from ``bucket`` (optionally under ``key_prefix``) read-only at
        ``mount_path``. GCS -> gcsfuse CSI volume + the ``gke-gcsfuse/volumes``
        pod annotation; S3 -> Mountpoint-S3 CSI (readOnly). NEVER the workDir (that is a POSIX scratch volume, not an object
        mount). Backends without an object FUSE mount do not implement this.
        """
        raise NotImplementedError

    def nextflow_scratch_directives(self, work_dir: str) -> list[str]:
        """Nextflow config lines for the pipeline scratch workDir (ScratchWorkDir).

        The workDir is where Nextflow exchanges ``.command.run`` scripts and task
        I/O across head/process pods, so it must behave POSIX. GCS overlays the
        ``gs://`` workDir with Wave+Fusion (which mounts it as a local filesystem
        in each task pod); a mounted POSIX backend (an AWS EBS/EFS PVC) is the workDir directly with no Fusion overlay. Returns the
        backend-specific config directives so the compute adapter names no cloud.
        """
        raise NotImplementedError

    def image_storage_pip_packages(self) -> str:
        """Pip requirement string for the client libs a built image needs for this store.

        Baked into pipeline/notebook image recipes so a container can read/write the
        backend. GCS -> ``google-cloud-storage gsutil``; S3 -> ``boto3 awscli``.
        """
        raise NotImplementedError

    def cloud_build_copy_step(self, uri: str, dest: str) -> dict:
        """A managed-build step that copies object ``uri`` to local ``dest``.

        Returned to the cloud's managed image-builder (GCP Cloud Build today) as a
        step that stages a file into the build workspace. GCS uses the gsutil
        builder; the AWS realization (a CodeBuild phase) lands with the image-build
        seam. The cloud-specific builder/CLI lives here, not in the service layer.
        """
        raise NotImplementedError

    async def read_text(self, uri: str, *, encoding: str = "utf-8") -> str:
        """Download an object and decode it as text. Raises StorageObjectNotFound."""
        raise NotImplementedError

    async def read_bytes(self, uri: str) -> bytes:
        """Download an object as bytes. Raises StorageObjectNotFound."""
        raise NotImplementedError

    async def read_prefix(self, uri: str, length: int) -> bytes:
        """Download the FIRST ``length`` bytes of an object.

        A whole-object read is not an option for the case this exists for: a
        FASTQ's first record answers which flow cell and lane it came from, and
        the file holding it may be hundreds of GB. Every backend can serve a
        byte range, so this is a range request rather than a download the caller
        truncates.

        Returns fewer bytes when the object is shorter, and raises
        StorageObjectNotFound when there is none.
        """
        raise NotImplementedError

    async def write_text(self, uri: str, text: str, *, content_type: str = "text/plain") -> None:
        """Upload text to an object, replacing any existing object."""
        raise NotImplementedError

    async def write_bytes(self, uri: str, data: bytes, *, content_type: str = "application/octet-stream") -> None:
        """Upload bytes to an object, replacing any existing object."""
        raise NotImplementedError

    async def write_bytes_create_only(
        self,
        uri: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        metadata: dict[str, str] | None = None,
    ) -> ObjectIdentity:
        """Publish ``data`` at ``uri`` only if nothing exists there; return the published identity.

        Atomic against concurrent writers: an occupied key (before or during the write) raises
        DestinationExists and is left untouched. A failed write never leaves a partial object.
        ``metadata`` (``validate_object_metadata``) is published with the object in the same write.
        """
        raise ConditionalStorageUnsupported("create-only write")

    async def upload_file(
        self,
        uri: str,
        file_obj: BinaryIO,
        *,
        content_type: str | None = None,
        metadata: dict[str, str] | None = None,
        size_bytes: int | None = None,
        on_session: Callable[[str], None] | None = None,
    ) -> None:
        """Stream a file-like object to an object (does not buffer the whole body).

        A source that cannot seek (a decompressor, an archive member) is read forward once in bounded
        pieces and never rewound.

        ``metadata`` (``validate_object_metadata``) is stored with the object in the same write and returned by
        ``get_object_metadata``; an upload without it leaves the object with none, replacing any earlier.

        ``size_bytes``, when the caller knows it, is the exact length of the stream: a stream that ends
        early or runs longer is an error and nothing is published. ``on_session`` receives the handle of
        a provider upload session the adapter starts for a forward-only stream (an S3 multipart upload
        id; ``cancel_upload_session`` aborts it) before any byte is sent, so the caller can record it
        durably. A forward-only stream larger than ``MAX_STREAM_UPLOAD_BYTES`` is refused.
        """
        raise NotImplementedError

    async def upload_filename(
        self,
        uri: str,
        local_path: str,
        *,
        content_type: str | None = None,
        metadata: dict[str, str] | None = None,
    ) -> None:
        """Upload a local file to an object; ``metadata`` as for ``upload_file``."""
        raise NotImplementedError

    async def download_to_file(self, uri: str, file_obj: BinaryIO) -> None:
        """Stream an object into a file-like object (does not buffer the whole body)."""
        raise NotImplementedError

    async def download_to_filename(self, uri: str, local_path: str) -> None:
        """Download an object to a local file path."""
        raise NotImplementedError

    async def delete(self, uri: str) -> None:
        """Delete the live object at ``uri``. Idempotent: a missing object is not an error.

        On a versioned store this removes only the live name; stored versions are listed and deleted
        through ``list_object_versions`` and ``delete_object_versions``.
        """
        raise NotImplementedError

    async def exists(self, uri: str) -> bool:
        """Return True if the object exists."""
        raise NotImplementedError

    async def list_objects(
        self,
        uri_prefix: str,
        *,
        recursive: bool = True,
        max_results: int | None = None,
    ) -> list[StoredObject]:
        """List the live objects under a URI prefix as StoredObject records."""
        raise NotImplementedError

    async def list_object_versions(
        self, uri_prefix: str, *, page_token: str | None = None, page_size: int = 1000
    ) -> ObjectVersionPage:
        """One page of every stored entry under ``uri_prefix``: object versions, current and
        historical, and delete markers. Pass the returned token for the next page; None ends it.

        A listing that is denied or fails raises; it never reads as an empty store.
        """
        raise NotImplementedError

    async def delete_object_versions(self, versions: list[ObjectVersion]) -> list[VersionDeleteResult]:
        """Permanently delete exactly the listed entries; one result per entry, in order.

        An entry this backend cannot target (another provider's version, an ``etag:`` observation)
        is refused, never deleted untargeted. An already absent entry counts as deleted. A failure
        never raises: it is reported as refused (the provider declined) or unknown.
        """
        raise NotImplementedError

    async def copy(
        self,
        source_uri: str,
        dest_uri: str,
        *,
        create_only: bool = False,
        source_identity: ObjectIdentity | None = None,
        metadata: dict[str, str] | None = None,
    ) -> str:
        """Copy an object to a new URI. Returns the destination URI.

        By default an existing destination is replaced (callers rely on that). ``create_only``
        applies the ``copy_create_only`` contract instead.
        """
        raise NotImplementedError

    async def copy_create_only(
        self,
        source_uri: str,
        dest_uri: str,
        *,
        source_identity: ObjectIdentity | None = None,
        metadata: dict[str, str] | None = None,
    ) -> ObjectIdentity:
        """Publish a copy only if nothing exists at ``dest_uri``; return the published identity.

        Atomic against concurrent writers: an occupied destination (before or during the copy) raises
        DestinationExists and is left untouched. ``source_identity`` pins the exact source version;
        a different version raises ObjectChanged and publishes nothing. The destination's metadata is
        written in the same publication: the source's custom metadata without bioAF's reserved owner
        keys, overlaid with ``metadata`` (``owner_metadata``). The source is never removed, and an
        interrupted copy never leaves a partial object at the destination.
        """
        raise ConditionalStorageUnsupported("create-only copy")

    async def delete_if_unchanged(self, identity: ObjectIdentity) -> bool:
        """Delete exactly the object version ``identity`` names. True if deleted, False if absent.

        A different current version (replaced, rewritten, or an identity of another kind) raises
        ObjectChanged and deletes nothing. The expected identity is never ignored or coerced.
        """
        raise ConditionalStorageUnsupported("guarded delete")

    async def read_current(self, uri: str, *, max_bytes: int) -> CurrentObject:
        """The object's current bytes and the condition naming exactly that version, from one read.

        Raises StorageObjectNotFound when nothing is current (a delete marker is nothing), ObjectTooLarge
        when the object holds more than ``max_bytes`` (nothing is returned), and StorageAccessDenied when
        the provider refuses the read.
        """
        raise ConditionalStorageUnsupported("current-name read")

    async def delete_current(self, uri: str, condition: str) -> bool:
        """Make ``uri``'s name absent only while its current version is the one ``condition`` names.

        Never targets a stored version: on a versioned store the deleted version becomes noncurrent (S3
        adds a delete marker; GCS keeps the generation noncurrent), so no older version becomes current.
        True when deleted, False when nothing was current. Another current version raises ObjectChanged
        and nothing is deleted; a condition of another kind is never coerced. A refusal raises
        StorageAccessDenied. A request that may have applied raises StorageOutcomeUnknown: read the
        object again before any other change.
        """
        raise ConditionalStorageUnsupported("current-name delete")

    async def inspect_object(self, uri: str) -> ObjectObservation:
        """The object's identity and the custom metadata of that same version, read together.

        Raises StorageObjectNotFound if the object is absent.
        """
        raise NotImplementedError

    async def move(self, source_uri: str, dest_uri: str) -> str:
        """Move an object (copy, verify, then delete source). Returns the dest URI.

        Fail-safe: if the copy or its verification fails, the source is left
        intact and an error is raised.
        """
        raise NotImplementedError

    async def get_object_metadata(self, uri: str) -> ObjectMetadata:
        """Return size/checksum/content-type for an object without downloading it.

        Raises StorageObjectNotFound if the object is absent.
        """
        raise NotImplementedError

    async def object_identity(self, uri: str) -> ObjectIdentity:
        """The object's size, version identity, and native MD5 when trustworthy (see ObjectIdentity).

        Raises StorageObjectNotFound if the object is absent.
        """
        raise NotImplementedError

    async def stream_md5(
        self,
        identity: ObjectIdentity,
        *,
        chunk_size: int = DIGEST_CHUNK_BYTES,
        on_progress=None,
    ) -> ObjectDigest:
        """MD5 of exactly the object version ``identity`` names, read in order in bounded chunks.

        Blocking reads and hashing run off the event loop; nothing is staged on the host and the bytes
        are hashed as stored (a gzip is not decompressed). ``on_progress(bytes_done)`` is awaited after
        each chunk. Raises ObjectChanged if the object was replaced or its size differs. Cancellation
        closes the stream.
        """
        raise NotImplementedError

    async def open_relay(self, uri: str, size: int, resume: dict | None = None):
        """A resumable backend-side upload of exactly ``size`` bytes to the fresh object ``uri``
        (``storage.relay.RelayUpload``). ``resume`` is an earlier relay's ``state()``; progress the store
        cannot confirm is redone. Raises ``RelayStateInvalid`` when the state names another relay."""
        raise NotImplementedError

    async def abort_incomplete_uploads(self, prefix_uri: str) -> int:
        """End every unfinished multipart upload under ``prefix_uri`` (an interrupted CLI copy leaves one, and
        it keeps accruing storage). Returns how many were ended; a store without such uploads ends none."""
        return 0

    async def abandon_relay(self, uri: str, resume: dict) -> None:
        """End the writer an earlier relay's ``state()`` names (an S3 multipart upload, a GCS resumable
        session, a local staging file) so nothing more can arrive. An already ended writer is not an error."""
        raise NotImplementedError

    async def range_sha256(self, identity: ObjectIdentity, offset: int, length: int) -> str:
        """SHA-256 of exactly ``length`` bytes at ``offset`` of the object version ``identity`` names.

        Reads in bounded chunks off the event loop; a replaced object, a short range or a size change raises
        ObjectChanged. For proving a large saved file one range at a time (Work Node Stop).
        """
        raise NotImplementedError

    async def read_version(self, identity: ObjectIdentity, *, max_bytes: int) -> bytes:
        """Exactly the bytes of the object version ``identity`` names (a staged chunk), at most
        ``max_bytes`` of them (ValueError when the version is larger). A replaced object, or a version
        whose size differs, raises ObjectChanged. Blocking reads run off the event loop."""
        raise NotImplementedError

    async def soft_delete_retention_seconds(self, uri: str) -> int:
        """How long the provider keeps data deleted from this container recoverable (and stored).

        0 when deletion is final (S3 versions, a filesystem). A policy that cannot be read raises; it
        is never reported as 0.
        """
        raise NotImplementedError

    async def get_bucket_info(self, uri: str) -> dict:
        """Return coarse container-level info (e.g. ``{"versioning_enabled": bool}``).

        Backend-specific and intentionally coarse; backends without the concept
        raise or report None. Detailed bucket enumeration/lifecycle is a
        Tier-2 concern (Phase 9), not part of this method.
        """
        raise NotImplementedError

    # Stores live in configured, named containers (buckets). A mounted filesystem
    # names each store's directory after the store instead.
    named_containers: bool = True

    async def inspect_container(self, uri: str) -> ContainerObservation:
        """Read-only inspection of the container (bucket, export) ``uri`` lives in.

        Reports whether the provider confirms the container exists, is missing,
        refuses access, or did not answer, with the provider's native owner and
        incarnation evidence. Never creates, mounts, or modifies anything, and never
        carries raw provider error text. A backend that cannot inspect reports
        ``UNSUPPORTED``.
        """
        return ContainerObservation(presence=ContainerPresence.UNSUPPORTED, limits=("presence",))

    async def is_current_version(self, identity: ObjectIdentity) -> bool:
        """Whether the object now at ``identity.uri`` is exactly the recorded version, whatever form the
        recorded version takes (the store's own comparison: an S3 ETag and its version ID name one object).
        Raises only normalized errors (``StorageObjectNotFound``, ``StorageAccessDenied``, ``StorageUnavailable``)."""
        return (await self.current_identity(identity.uri)).version == identity.version

    async def current_identity(self, uri: str) -> ObjectIdentity:
        """``object_identity`` for a serving decision, raising only normalized errors."""
        try:
            return await self.object_identity(uri)
        except Exception as exc:
            raise self.normalized_read_error(exc, uri) from exc

    def normalized_read_error(self, exc: Exception, uri: str) -> Exception:
        """The BAL's own error for a provider read error (each provider maps its SDK's errors)."""
        from app.adapters.models import StorageAccessDenied, StorageObjectNotFound, StorageUnavailable

        if isinstance(exc, (StorageObjectNotFound, StorageAccessDenied, StorageUnavailable)):
            return exc
        return StorageUnavailable(uri, type(exc).__name__)

    async def require_kept_versions(self, uri: str) -> None:
        """Raise ``UnpinnableVersion`` when the store holding ``uri`` does not keep object versions (the
        documented support decision), with read errors normalized. GCS keeps generations and the local store its
        own stamps, so by default every store does."""
        return None

    async def pinned_identity(self, identity: ObjectIdentity) -> ObjectIdentity:
        """The immutable version ``identity`` names, in the form a pinned read or copy uses; raises
        ``UnpinnableVersion`` when the store has none (the one decision for download and staging)."""
        from app.adapters.models import UnpinnableVersion, immutable_version

        if immutable_version(identity.version):
            return identity
        raise UnpinnableVersion("this version is not immutable")

    async def sign_version_read(self, identity: ObjectIdentity, *, expiry_seconds: int = 3600) -> str:
        """A time-limited signed read of exactly the object version ``identity`` names (a GCS generation, an S3
        version ID, the local store's own stamp in local mode), never whatever is at its name later. The one
        decision of what this store can pin: raises ``UnpinnableVersion`` for any other version (an S3 ETag)."""
        raise NotImplementedError

    async def generate_signed_url(
        self,
        uri: str,
        *,
        method: str = "GET",
        expiry_seconds: int = 3600,
        content_type: str | None = None,
    ) -> str:
        """Mint a time-limited signed URL for direct client access to an object.

        Backends without this ability declare ``signed_url_upload=False``
        and raise CapabilityNotSupported. GCS/S3 support it.
        """
        raise NotImplementedError

    async def sign_download(self, uri: str, *, max_ttl_seconds: int, min_ttl_seconds: int) -> SignedDownload:
        """A GET link for ``uri`` valid for at most ``max_ttl_seconds``, with its truthful expiry.

        The link may be shorter than the maximum when the signing identity expires sooner, but
        never shorter than ``min_ttl_seconds`` plus the backend's handoff allowance: the backend
        raises ``StorageUnavailableError`` rather than issue a link that dies early. Backends that
        cannot sign raise CapabilityNotSupported.
        """
        raise NotImplementedError

    async def check_signed_download(self, *, min_ttl_seconds: int) -> None:
        """Raise ``StorageUnavailableError`` now if a link of ``min_ttl_seconds`` cannot be signed.

        An early, cheap eligibility check before expensive work; ``sign_download`` checks again.
        """
        return None

    async def create_resumable_upload_url(
        self,
        uri: str,
        *,
        content_type: str = "application/octet-stream",
        size_bytes: int | None = None,
        origin: str | None = None,
        create_only: bool = False,
    ) -> str:
        """Create a resumable upload session URL the client PUTs bytes to directly.

        ``origin`` lets the backend accept the cross-origin upload without
        bucket-level CORS config. Backends without direct client upload
        declare ``signed_url_upload=False`` and raise CapabilityNotSupported.
        """
        raise NotImplementedError

    # -- Direct-upload sessions bioAF can inspect and cancel (11F/11G) ----------
    #
    # A browser uploads to a provider session rather than a presigned PUT, so bioAF can ask
    # whether bytes may still arrive and cancel it with the provider's confirmation. Backends
    # without direct client upload raise CapabilityNotSupported.

    async def begin_upload_session(
        self,
        uri: str,
        *,
        content_type: str = "application/octet-stream",
        size_bytes: int | None = None,
        origin: str | None = None,
    ) -> UploadSessionGrant:
        raise CapabilityNotSupported("signed_url_upload", "This storage backend has no direct upload sessions.")

    async def sign_upload_parts(self, uri: str, handle: str, part_numbers: list[int]) -> dict[int, str]:
        """Signed URLs for the given parts of a multipart session (S3 only)."""
        raise CapabilityNotSupported("signed_url_upload", "This storage backend has no upload parts to sign.")

    async def finish_upload_session(self, uri: str, handle: str, parts: list[UploadedPart]) -> None:
        """Assemble the object from its uploaded parts (S3); a GCS session finishes itself."""
        raise CapabilityNotSupported("signed_url_upload", "This storage backend has no direct upload sessions.")

    async def inspect_upload_session(self, uri: str, handle: str) -> UploadSessionStatus:
        raise CapabilityNotSupported("signed_url_upload", "This storage backend has no direct upload sessions.")

    async def cancel_upload_session(self, uri: str, handle: str) -> UploadSessionStatus:
        """Cancel the session and report what the provider confirms afterwards.

        ``ENDED`` confirms nothing more can arrive and nothing was stored; ``COMPLETED`` means the
        object landed first (the caller cleans it up); ``ACTIVE`` or ``UNKNOWN`` mean not confirmed.
        """
        raise CapabilityNotSupported("signed_url_upload", "This storage backend has no direct upload sessions.")

    # -- Bucket-admin enumeration (Tier-2 / Phase 9) --------------------------
    #
    # Rich bucket-level enumeration (per-bucket size/lifecycle/versioning, and
    # project-level bucket listing). The cloud SDK that walks buckets lives in
    # the adapter; the service layer consumes neutral results. Non-abstract so
    # backends without the concept keep the degenerate default.

    async def get_bucket_admin_metrics(self, bucket_name: str) -> BucketAdminMetrics:
        """Return rich admin metrics for a single named bucket.

        Backends without buckets return the degenerate default.
        """
        return BucketAdminMetrics()

    async def delete_bucket(self, bucket_name: str) -> None:
        """Delete a bucket and ALL of its contents. DESTRUCTIVE and irreversible.

        Used by orphaned-resource cleanup. Backends without buckets raise.
        """
        raise NotImplementedError

    async def list_lifecycle_policies(self, prefix: str) -> list[dict]:
        """List lifecycle policy status for buckets matching ``prefix``.

        Each entry is ``{"bucket_name", "rules", "enabled"}``. Backends without
        buckets return ``[]``.
        """
        return []

    async def query_bucket_stats(self, prefix: str) -> list[dict]:
        """Per-bucket usage for buckets matching ``prefix``.

        Each entry is ``{"name", "total_bytes", "object_count", "by_storage_class"}``.
        Backends without buckets return ``[]``.
        """
        return []


class NotebookProvider(ABC):
    """Abstract interface for notebook session backends (Kubernetes)."""

    def capabilities(self) -> ProviderCapabilities:
        """Declare what this backend can do. Default: nothing (see ComputeProvider)."""
        return ProviderCapabilities()

    async def load_cluster_config(self, force: bool = False) -> dict | None:
        """Optionally pre-load backend config at startup. No-op by default."""
        return None

    def reserve_workload(
        self, session_id: int, user_id: int, session_type: str, *, organization_id: int | None = None
    ) -> NotebookWorkload | None:
        """The resources a launch of this session will create, named before anything is created.

        None when this backend does not manage notebook workloads this way (simulated).
        """
        return None

    @property
    def manages_workloads(self) -> bool:
        """Whether this backend's notebook sessions own provider resources bioAF must release."""
        return False

    def resolve_workload(self, ns) -> tuple[NotebookWorkload | None, str | None]:
        """The workload a recorded session owns, or (None, why not)."""
        return None, "not managed by this backend"

    def recorded_workload(self, ns) -> NotebookWorkload | None:
        """The workload a recorded session owns, or None when this backend manages none."""
        return self.resolve_workload(ns)[0]

    async def live_pod_uid(self, workload: NotebookWorkload) -> str:
        """The UID of the running Pod that carries this workload's identity (plan 03.5A).

        Raises ConnectionUnavailableError when no such Pod can be confirmed. The default manages no
        Pods and confirms none.
        """
        from app.exceptions import ConnectionUnavailableError

        raise ConnectionUnavailableError("This session's workload cannot be confirmed.", reason="unconfirmed")

    async def labelled_workloads(self) -> dict[int, list[str]]:
        """Session id -> names of the session-labelled resources that exist (empty when not managed)."""
        return {}

    async def workload_cluster(self) -> str | None:
        """An identifier for the cluster workloads are created in, recorded with each launch."""
        return None

    async def workload_cluster_instance(self) -> str | None:
        """The cluster instance (endpoint and CA fingerprint) this backend's client targets now.

        Recorded with each reservation; every later action is refused through a client for another
        instance. None when this backend manages no cluster workloads, or the instance cannot be read.
        """
        return None

    async def inspect_exposure(self, workload: NotebookWorkload, *, apply: bool) -> ExposureObservation:
        """Containment's read (and, on ``apply``, change) of ``workload``'s own Service, on its recorded cluster.

        The default manages no Services and reads nothing."""
        return ExposureObservation(exposed=None, detail="not managed by this backend")

    async def proxy_client(self, workload: NotebookWorkload):
        """The client the notebook gateway proxies one request through, for the verified ``workload`` (its
        recorded instance, and its running Pod under the shared ownership rule, checked through that client).
        The default manages no Pods and confirms none."""
        from app.exceptions import ConnectionUnavailableError

        raise ConnectionUnavailableError("This session's destination cannot be confirmed.", reason="unconfirmed")

    async def read_owned_identity(self, workload: NotebookWorkload) -> OwnedIdentity:
        """A verified read of the objects under ``workload``'s names on its recorded cluster.

        Discovery only: it never authorizes an action. The application records what it returns through
        its one identity decision (an open launch window, or the operator's upgrade step) and acts only on
        recorded identity. The default manages no workloads and reads nothing.
        """
        return OwnedIdentity(state="unreadable")

    async def release_session_resources(self, workload: NotebookWorkload, confirm_release=None) -> WorkloadRelease:
        """Delete ``workload``'s resources after verifying they still belong to it; ``confirm_release`` (when
        given) is the caller's authority, confirmed again right before each delete."""
        raise NotImplementedError

    @abstractmethod
    async def launch_session(self, session_spec: dict) -> SessionInfo:
        """Start a Jupyter/RStudio session. Returns a SessionInfo."""

    @abstractmethod
    async def terminate_session(self, session_id: str, **kwargs) -> TerminationResult:  # type: ignore[override]
        """Stop a running session. Returns a TerminationResult."""

    @abstractmethod
    async def get_session_status(self, session_id: str, **kwargs) -> SessionStatus:
        """Get session health and resource usage.

        ``**kwargs`` carries backend-specific lookup hints (e.g. the K8s pod
        name / namespace) that some backends need to locate the session.
        """

    @abstractmethod
    async def list_sessions(self, filters: dict | None = None) -> list[SessionStatus]:
        """List active and recent sessions."""

    @abstractmethod
    async def get_connection_command(self, session_id: str) -> str:
        """Get SSH/exec command for direct access to the session."""

    def connection_setup_guide(self) -> str:
        """First-time client setup instructions to accompany a connection command.

        See ``ComputeProvider.connection_setup_guide``. The Kubernetes notebook backend implements it.
        """
        raise NotImplementedError

    async def describe_connection(self, target: ConnectionTarget) -> ConnectionDescription:
        """Verified terminal instructions for ``target``, checked against the live provider.

        Backends without a live resolver report ``ssh_exec`` unsupported; a formatted command
        string alone is not evidence that the workload exists or is reachable.
        """
        raise CapabilityNotSupported("ssh_exec")

    def connection_reference(self, target: ConnectionTarget) -> ConnectionTarget:
        """``target`` with this backend's launch defaults filled in (no provider I/O).

        Used for database-only listings; it is not evidence that the workload is live.
        """
        raise CapabilityNotSupported("ssh_exec")

    async def sync_session_storage(self, session_id: str, **kwargs) -> None:
        """Best-effort push of a running session's working files to durable storage.

        Used to snapshot a live session on demand. Default no-op for backends
        that don't need it (e.g. a shared-filesystem backend where the working
        dir is already persistent); the K8s backend execs a gsutil rsync inside
        the pod.
        """
        return None


class VmInstance(ABC):
    """Cloud-neutral VM lifecycle primitive (GCE today; EC2 in the AWS build).

    The single VM primitive that the work-node provider, future VM-compute, and
    install-time provisioning consume. A backend (``GceVmInstance`` / future
    ``Ec2VmInstance``) implements provision/delete/inspect/list; the work-node
    provider rides on one and exposes it under the ``WorkNodeProvider`` names the
    service layer uses. Selected per-cloud (POLICY ``work_node``: gce | ec2).
    """

    async def load_config(self, force: bool = False) -> dict:
        """Eagerly load + cache this backend's platform_config (called at registry init).

        The cloud-neutral name the registry calls on whichever VM backend is
        active (GCE reads its ``gcp_*`` config, EC2 its ``aws_*`` config). Default
        no-op so a backend that needs no startup config is safe.
        """
        return {}

    @abstractmethod
    async def provision(self, vm_spec: dict) -> VmInfo:
        """Create and start a VM. Returns a VmInfo."""

    @abstractmethod
    async def delete(self, instance_name: str, zone: str, **kwargs) -> TerminationResult:
        """Stop and delete a VM. Returns a TerminationResult."""

    @abstractmethod
    async def inspect(self, instance_name: str, zone: str) -> VmStatus:
        """Get VM status and external IP."""

    @abstractmethod
    async def list_instances(self, filters: dict | None = None) -> list[VmStatus]:
        """List managed VMs."""

    async def probe_zone_capacity(self, zones: list[str], machine_type: str = "e2-medium") -> str:
        """Return the first zone in ``zones`` with capacity for ``machine_type``.

        Default raises so a backend that cannot probe capacity fails loudly rather
        than silently. The GCE backend implements it via a throwaway instance insert.
        """
        raise NotImplementedError("This VM backend cannot probe zone capacity")


async def provision_first_candidate(provider, vm_spec: dict) -> VmInfo:
    """The VmInstance ``provision`` primitive on a Work Node backend: one request to the first candidate.

    No failover, journal or readiness: the Work Node lifecycle (``work_node_lifecycle.place``) owns those.
    Raises when the provider refuses the request or its answer is uncertain.
    """
    target = await provider.launch_target(vm_spec)
    outcome = await provider.send_request(
        vm_spec, target.placements[0], idempotency=vm_spec.get("launch_attempt_id") or None
    )
    if outcome.kind != "created" or outcome.instance is None:
        raise RuntimeError(f"VM request {outcome.kind}: {outcome.reason or outcome.detail or 'no answer'}")
    instance = outcome.instance
    return VmInfo(
        instance_name=instance.name,
        status=ServiceState.RUNNING if outcome.detail == "local" else ServiceState.STARTING,
        zone=instance.zone,
        access_url="ssh://127.0.0.1:22" if outcome.detail == "local" else None,
        provider_details={
            "provider_instance_id": instance.provider_instance_id,
            "gcp_project_id": target.location if target.provider == "gce" else None,
        },
    )


class WorkNodeProvider(ABC):
    """Abstract interface for work node VM backends (GCE)."""

    @property
    def is_local(self) -> bool:
        """Simulated (local mode) Work Nodes have no VM to observe, contact, save or delete. Every backend
        states it; callers read this typed property rather than inspecting the adapter."""
        return False

    def capabilities(self) -> ProviderCapabilities:
        """Declare what this backend can do. Default: nothing (see ComputeProvider)."""
        return ProviderCapabilities()

    @abstractmethod
    async def launch_vm(self, vm_spec: dict) -> VmInfo:
        """Create and start a work-node VM. Returns a VmInfo."""

    def output_sync_command(self, prefix_uri: str) -> str:
        """The node-side command that copies /outputs to ``prefix_uri`` without following links."""
        raise NotImplementedError(f"{type(self).__name__} cannot save Work Node outputs")

    async def observe_instance(self, binding: dict, *, report=None):
        """One read of a bound instance (``work_node_inventory.InstanceObservation``); never raises.

        ``report`` (async, ``report(immutable_id, deletion=None)``): awaited with what the read meets before the rest
        of it runs: another VM's ID under the bound name, or (``deletion``) the bound VM's deletion facts as each is
        read, so the lifecycle persists them even when the read is then cut short. A ``report`` that raises ends the
        read. Adapters collect facts only; the lifecycle decides."""
        from app.platform.work_node_inventory import InstanceObservation

        return InstanceObservation(state="unknown")

    async def delete_instance(self, binding: dict, *, on_sent=None, report=None) -> bool | None:
        """Request deletion of the bound instance by its recorded identity; True when accepted.

        ``report``: as for ``observe_instance``, for any other VM's ID a pre-delete check reads (the deletion is then
        refused, and the ID is reported first).

        ``on_sent`` (async, given the provider's operation name) is awaited as soon as the provider has the
        request as an operation, before its result is awaited. Acceptance is not confirmation: the Stop
        owner confirms the instance is gone.
        """
        return False

    async def settle_deletion(self, binding: dict, *, operation: str | None) -> str:
        """What the provider's own record of exactly this deletion (``operation``, recorded when it was sent)
        proves: ``"accepted"`` (it succeeded), ``"refused"`` (it finished with an error) or ``"unknown"``. No
        recorded operation, another VM's operation or anything unreadable is unknown: an unrelated failure is
        never evidence about this deletion, and neither is elapsed time. Never raises."""
        return "unknown"

    @abstractmethod
    async def get_vm_status(self, instance_name: str, zone: str) -> VmStatus:
        """Get VM status and external IP."""

    @abstractmethod
    async def list_vms(self, filters: dict | None = None) -> list[VmStatus]:
        """List active work node VMs."""

    async def launch_discovery(self, vm_spec: dict):
        """Any cloud read ``launch_target`` needs, made by the launch before it locks anything and passed back to
        ``launch_target`` as ``discovery``; None when the provider needs none or found nothing to read."""
        return None

    async def launch_target(self, vm_spec: dict, discovery=NOT_DISCOVERED):
        """Where a new launch may place its VM (LaunchTarget), from one fresh deployment snapshot.

        Raises ValidationError when the deployment is missing, malformed or mixed: no fallback.
        """
        from app.exceptions import ValidationError

        raise ValidationError(f"{type(self).__name__} cannot place Work Nodes")

    async def inspect_image(self, reference: dict) -> list | None:
        """The images a launch reference names, as ``vm_image_policy.VmImageFacts`` (None: unreadable)."""
        return None

    async def offered_zones(self, vm_spec: dict, target) -> set[str] | None:
        """The target's zones that offer the requested machine; None when the provider has no such check
        or the lookup failed (the provider's own refusal of a request is then authoritative)."""
        return None

    async def incompatible_image(self, vm_spec: dict, target) -> str | None:
        """Why the pinned image cannot boot on the requested machine ("architecture", "boot_mode"), or None
        when it can or the provider cannot say (its own refusal of a request is then authoritative)."""
        return None

    async def send_request(
        self,
        vm_spec: dict,
        placement: "Placement",
        *,
        idempotency: str | None,
        report: "ReportEvidence | None" = None,
    ) -> "RequestOutcome":
        """Send one candidate request and report what the provider's answer proves (RequestOutcome).

        ``report``: awaited with everything known so far (operation, every immutable ID observed) each time an
        observation adds evidence while the request is outstanding, before the final answer: a cancelled or
        interrupted sender never loses evidence it had seen. ``RequestOutcome.reported`` carries every ID seen.
        """
        from app.exceptions import ValidationError

        raise ValidationError(f"{type(self).__name__} cannot place Work Nodes")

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
        """Every cloud fact about a launch's recorded requests, normalized and undecided (``LaunchFacts``): what each
        request made, every instance reported for it, its visibility and its deletion state. ``report`` is awaited
        with each newly observed (request key, immutable ID) before the read goes on; when it fails the read stops.
        ``inventory``: also list the recorded ``deployment`` (never the current configuration) for every VM of this
        launch (``work_node_evidence.with_listing``, through ``inventory_instances``), page by page.
        Providers collect facts only: every decision is ``work_node_evidence.launch_verdict``'s. The default reads
        nothing, so it proves nothing."""
        from app.platform.work_node_evidence import REQUEST_UNKNOWN, LaunchFacts
        from app.platform.work_node_journal import coerce_requests

        live = [r for r in coerce_requests(requests) if r.state != "refused"]
        return LaunchFacts(requests={r.key: REQUEST_UNKNOWN for r in live}, complete=not live and not inventory)

    async def settle_launch(
        self,
        requests: "Sequence[LaunchRequest]",
        *,
        session_id: int,
        attempt_id: str | None = None,
        deployment: dict | None = None,
    ) -> "LaunchOutcome":
        """A launch's outcome from its requests alone: this provider's facts judged by the one shared decision
        (``launch_verdict``). Not overridden by any provider (the BAL contract test checks it): providers supply
        ``launch_facts`` only. The lifecycle decides with the launch's full journal through the same verdict."""
        from types import SimpleNamespace

        from app.platform.work_node_evidence import launch_verdict, outcome_of
        from app.platform.work_node_journal import coerce_requests

        facts = await self.launch_facts(requests, session_id=session_id, attempt_id=attempt_id, deployment=deployment)
        journal = SimpleNamespace(requests=tuple(coerce_requests(requests)), removal=None)
        return outcome_of(launch_verdict(journal, facts), facts)

    async def inventory_instances(self, deployment: dict | None = None, *, session_id=None, on_page=None) -> list:
        """Every existing bioAF Work Node instance in this installation, as ManagedInstance records.

        Used by the first-update gate (``app.services.work_node_readiness``). Unlike ``list_vms`` it
        raises ``InventoryUnavailable`` instead of returning an empty list when the provider cannot
        answer. The default raises: a backend that cannot inventory its nodes cannot prove safety.
        ``deployment``: list that recorded deployment (``location`` the GCP project, ``region`` the AWS Region) instead
        of the configured one. ``session_id``: only that work node's instances. ``on_page``: awaited with each page's
        records (including any without an immutable ID) before the next page is read; a page that cannot be read
        raises after the earlier ones were passed.
        """
        from app.platform.work_node_inventory import InventoryUnavailable

        raise InventoryUnavailable(f"{type(self).__name__} cannot list its Work Node instances")

    async def probe_zone_capacity(self, zones: list[str], machine_type: str = "e2-medium") -> str:
        """Return the first zone in ``zones`` with capacity for ``machine_type``.

        Pre-flight check before provisioning so a per-zone stockout does not hang
        the deploy. Backend-specific; the default raises so a backend that cannot
        probe capacity fails loudly rather than silently. The GCE adapter
        implements it via a throwaway instance insert.
        """
        raise NotImplementedError("This work-node backend cannot probe zone capacity")


class CellxgeneProvider(ABC):
    """Abstract interface for cellxgene visualization backends."""

    def capabilities(self) -> ProviderCapabilities:
        """Declare what this backend can do. Default: nothing (see ComputeProvider)."""
        return ProviderCapabilities()

    async def load_cluster_config(self, force: bool = False) -> dict | None:
        """Optionally pre-load backend config at startup. No-op by default."""
        return None

    @abstractmethod
    async def deploy(
        self, publication_id: int, storage_uri: str, dataset_name: str, *, workload: ViewerWorkload | None = None
    ) -> CellxgeneInstance:
        """Deploy a cellxgene instance for an h5ad dataset at ``storage_uri``.

        ``storage_uri`` is the dataset's neutral storage URI (``gs://`` on GCP,
        ``s3://`` on AWS). Returns a CellxgeneInstance; backend specifics (pod
        name, namespace) live in its provider_details.
        """

    @abstractmethod
    async def teardown(self, publication_id: int, *, workload: ViewerWorkload | None = None) -> CellxgeneInstance:
        """Tear down a cellxgene instance (``workload``: the recorded attempt). Returns a CellxgeneInstance
        (stopped)."""

    @abstractmethod
    async def get_status(self, publication_id: int, *, workload: ViewerWorkload | None = None) -> CellxgeneInstance:
        """Get the status of a cellxgene instance (``workload``: the recorded attempt)."""

    async def workload_cluster_instance(self) -> str | None:
        """The cluster instance this backend's client targets now, or None (no cluster)."""
        return None

    async def observe_viewer(self, workload: ViewerWorkload) -> ViewerObservation:
        """One read of a recorded viewer (step 10). Backends without viewers on a cluster do not support it."""
        raise NotImplementedError

    async def read_viewer_identity(self, workload: ViewerWorkload) -> ViewerIdentityRead:
        """Each viewer resource read once for identity discovery (owned with its UID, absent, foreign, unknown) on
        the recorded cluster. Backends without viewers on a cluster do not support it."""
        raise NotImplementedError

    async def release_viewer(self, workload: ViewerWorkload, *, service_only: bool = False) -> ViewerRelease:
        """Release a recorded viewer, verified (step 10)."""
        raise NotImplementedError

    async def list_viewer_services(self, *, expected_instance: str | None = None) -> ViewerInventory:
        """Managed Services in the viewer namespace (compute teardown inventory), listed on
        ``expected_instance`` (refused on any other cluster) and naming the instance it describes."""
        return ViewerInventory()
