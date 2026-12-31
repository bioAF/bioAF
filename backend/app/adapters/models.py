"""Normalized return models for the BioAF Adapter Layer (BAL).

The BAL's methods historically returned untyped ``dict``s whose shape was
defined only by the Kubernetes adapter. These Pydantic models make the contract
explicit and backend-neutral so each backend is built to satisfy
a written interface rather than reverse-engineered from dict keys.

Two rules every model follows:

1. **Normalized fields are first-class.** The fields here are the ones core
   logic and the UI may depend on, and they mean the same thing on every
   backend. Where a backend cannot produce a field, it is ``Optional`` and the
   corresponding capability flag is False (see ``capabilities.py``); logic keys
   off the capability, never a null guess.
2. **Backend specifics go in ``provider_details``.** An opaque dict for extras
   that are meaningful only to one backend (K8s pod name, GKE phase, GCS md5).
   Detail/disclosure views may render it; core logic must not branch on it.

Only methods that return a dict / list[dict] get a model. Methods that already
return a plain ``str`` (get_job_logs, get_connection_command, resolve_*_path)
are left as strings.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from enum import Enum

from pydantic import BaseModel, Field, model_validator

from app.exceptions import ValidationError


class JobState(str, Enum):
    """Canonical lifecycle of a batch compute job, identical across backends.

    Matches the status vocabulary pipeline_run / experiment already expect, so
    routing through the BAL introduces no status-machine drift.
    """

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ServiceState(str, Enum):
    """Lifecycle of a long-running service resource: notebook sessions, work-node
    VMs, and cellxgene instances all share this vocabulary."""

    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    ERROR = "error"
    UNKNOWN = "unknown"


def to_service_state(value: str | None) -> ServiceState:
    """Coerce a backend status string to a ServiceState; unrecognized -> UNKNOWN.

    Backends emit raw status strings (e.g. a GCE ``TERMINATED``); this keeps an
    unexpected value from crashing the boundary, mapping it to UNKNOWN instead.
    """
    try:
        return ServiceState(value)
    except ValueError:
        return ServiceState.UNKNOWN


def to_job_state(value: str | None) -> JobState:
    """Coerce a backend status string to a JobState; unrecognized -> FAILED.

    An unknown terminal-ish value is treated as FAILED rather than silently
    dropped, so a job never appears stuck in a non-existent state.
    """
    try:
        return JobState(value)
    except ValueError:
        return JobState.FAILED


# --- Compute -----------------------------------------------------------------


class CostEstimate(BaseModel):
    """Estimated cost of a job. cost_estimation capability gates whether this is
    meaningful (off on-prem)."""

    estimated_cost_usd: float
    currency: str = "USD"
    basis: str = ""
    provider_details: dict = Field(default_factory=dict)


class JobSubmitResult(BaseModel):
    job_id: str
    status: JobState = JobState.QUEUED
    estimated_cost: CostEstimate | None = None
    provider_details: dict = Field(default_factory=dict)


class TerminationReason(BaseModel):
    container: str | None = None
    exit_code: int | None = None
    reason: str | None = None


class JobStatus(BaseModel):
    job_id: str
    status: JobState
    started_at: str | None = None
    completed_at: str | None = None
    created_at: str | None = None
    exit_code: int | None = None
    termination_reasons: list[TerminationReason] = Field(default_factory=list)
    provider_details: dict = Field(default_factory=dict)


class ProcessInfo(BaseModel):
    """One process/task within a pipeline run (e.g. a Nextflow task)."""

    name: str
    status: str
    cpu: float | None = None
    memory_gb: float | None = None
    duration_s: int | None = None
    task_id: str | None = None
    attempt: int | None = None
    exit_code: int | None = None


class JobProgress(BaseModel):
    percent_complete: float
    processes: list[ProcessInfo] = Field(default_factory=list)
    provider_details: dict = Field(default_factory=dict)


class NodePoolStatus(BaseModel):
    name: str
    machine_type: str | None = None
    min_nodes: int | None = None
    max_nodes: int | None = None
    # Nodes observed running in the pool; None when they could not be read (never a target size).
    current_nodes: int | None = None
    # The capacity the provider is asked to maintain, where it reports one (EKS desiredSize); None otherwise.
    desired_nodes: int | None = None
    status: str | None = None
    spot: bool | None = None


class ClusterStatus(BaseModel):
    controller_status: str | None = None
    node_pools: list[NodePoolStatus] = Field(default_factory=list)
    # None when any pool's nodes could not be observed.
    total_nodes: int | None = 0
    active_nodes: int | None = 0
    queue_depth: int = 0
    health: str | None = None
    provider_details: dict = Field(default_factory=dict)


class ClusterDetail(BaseModel):
    """Provider-neutral cluster detail with node-pool breakdown.

    Richer than ``ClusterStatus`` (which the compute dashboard aggregates): it
    carries the cluster's own name/status/node-count plus per-pool detail, with
    ``status`` fields already mapped to neutral strings so the service layer
    consumes no backend status enum. Backends without a managed control plane
    do not implement it.
    """

    name: str
    status: str
    # Observed nodes; None when any pool's nodes could not be read.
    node_count: int | None = 0
    node_pools: list[NodePoolStatus] = Field(default_factory=list)


class ClusterProbe(BaseModel):
    """Liveness probe of a (possibly orphaned) cluster looked up by name.

    ``state`` is a mapped status string ("RUNNING"/"PROVISIONING"/.../"UNKNOWN")
    "NOT_FOUND" when the provider reports no such cluster at that location, or
    "UNVERIFIED" when the probe failed (denied, unavailable). ``endpoint``/``ca_cert``
    let an orphan-adoption flow re-populate connection config without the caller
    touching a backend cluster object.
    """

    state: str
    endpoint: str | None = None
    ca_cert: str | None = None
    # The cluster's own region or zone, as the provider reports it.
    location: str | None = None


class NodePoolMetrics(BaseModel):
    name: str
    cpu_utilization_pct: float | None = None
    memory_utilization_pct: float | None = None
    cost_rate_hourly: float | None = None


class ClusterMetrics(BaseModel):
    cpu_utilization_pct: float | None = None
    memory_utilization_pct: float | None = None
    cost_burn_rate_hourly: float | None = None
    node_pools: list[NodePoolMetrics] = Field(default_factory=list)
    provider_details: dict = Field(default_factory=dict)
    # Set when the cluster could not be read (e.g. "cluster_location_unknown",
    # "provider_unavailable"): the values are a fallback, not observed zero activity.
    unavailable: str | None = None


# --- Storage -----------------------------------------------------------------


class StorageStore(str, Enum):
    """The logical object stores the application writes to.

    Callers name a *purpose* (where does this object belong) and the adapter
    resolves it to a concrete backend location (a GCS or S3 bucket). Callers never name a bucket. The members map
    one-to-one onto the platform_config ``*_bucket_name`` keys.
    """

    INGEST = "ingest"
    RAW = "raw"
    WORKING = "working"
    RESULTS = "results"
    REFERENCES = "references"
    LITERATURE = "literature"
    CONFIG_BACKUPS = "config_backups"
    BACKUPS = "backups"


class ContainerPresence(str, Enum):
    """What a provider says about a store's container (bucket, export root).

    Container absence is distinct from object absence and from a refused read:
    only ``MISSING`` means the provider confirmed the container does not exist.
    """

    PRESENT = "present"
    MISSING = "missing"
    FORBIDDEN = "forbidden"
    UNAVAILABLE = "unavailable"
    NOT_MOUNTED = "not_mounted"
    UNSUPPORTED = "unsupported"


class ContainerObservation(BaseModel):
    """One read-only inspection of a container; never carries raw provider error text.

    ``owner`` is the provider's native owner evidence (GCS project number, or
    ``own-account`` / ``other-account`` for S3); ``created_at`` is the native
    incarnation evidence. ``limits`` names what this backend could not check.
    """

    presence: ContainerPresence
    owner: str | None = None
    created_at: datetime | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    limits: tuple[str, ...] = ()
    simulated: bool = False


class UploadSessionState(str, Enum):
    """What the provider says about a direct-upload session.

    ``ACTIVE``: it may still accept bytes. ``COMPLETED``: the object is stored. ``ENDED``: it can
    accept nothing more and stored nothing (cancelled or expired). ``UNKNOWN``: the provider did
    not give an answer, so nothing may be concluded.
    """

    ACTIVE = "active"
    COMPLETED = "completed"
    ENDED = "ended"
    UNKNOWN = "unknown"


class UploadSessionStatus(BaseModel):
    state: UploadSessionState
    received_bytes: int | None = None


class UploadSessionGrant(BaseModel):
    """A provider session a browser uploads to directly, and bioAF can inspect and cancel.

    ``handle`` identifies the session to the provider (a GCS resumable session URL, itself a
    bearer credential, or an S3 multipart upload ID). ``url`` is where a GCS client sends bytes;
    an S3 client asks for a signed URL per part of ``part_size`` bytes.
    """

    protocol: Literal["gcs_resumable", "s3_multipart"]
    handle: str
    url: str | None = None
    part_size: int | None = None


class UploadedPart(BaseModel):
    number: int = Field(ge=1, le=10_000)
    etag: str = Field(min_length=1, max_length=256)


class UnpinnableVersion(ValueError):
    """The store cannot sign a read of exactly this recorded version (an S3 ETag, or a version of another
    store): a caller refuses rather than sign whatever is at the name now."""


class StorageObjectNotFound(Exception):
    """Raised when a read/download/metadata op targets an object that is absent.

    Normalizes the backend's not-found error (GCS ``NotFound``, S3 404, a missing local
    path) so callers never catch ``google.api_core`` exceptions directly.
    """

    def __init__(self, uri: str, message: str | None = None) -> None:
        self.uri = uri
        super().__init__(message or f"Storage object not found: {uri}")


class ObjectChanged(Exception):
    """The object no longer matches the identity a digest was bound to (replaced, rewritten, or gone)."""

    def __init__(self, uri: str) -> None:
        self.uri = uri
        super().__init__(f"Storage object changed: {uri}")


class ConditionalStorageUnsupported(NotImplementedError):
    """This backend cannot yet copy create-only or delete by identity; nothing was copied or deleted."""


class IncompleteObjectRead(Exception):
    """The provider returned fewer (or more) bytes than the object holds; none of it is returned."""

    def __init__(self, uri: str) -> None:
        self.uri = uri
        super().__init__(f"Storage object read was incomplete: {uri}")


class ObjectTooLarge(Exception):
    """An object is larger than the caller's bound, so none of it was returned."""

    def __init__(self, uri: str) -> None:
        self.uri = uri
        super().__init__(f"Storage object is larger than allowed: {uri}")


class StorageAccessDenied(Exception):
    """The provider refused the request for lack of permission (never read as an absent object)."""

    def __init__(self, uri: str, code: str | None = None) -> None:
        self.uri = uri
        self.code = code
        super().__init__(f"Storage access denied: {uri}")


class StorageUnavailable(Exception):
    """The store did not answer a read, or failed it (a timeout, a server error): no answer about the object."""

    def __init__(self, uri: str, reason: str | None = None) -> None:
        self.uri = uri
        self.reason = reason
        super().__init__(f"Storage unavailable: {uri}")


class StorageOutcomeUnknown(Exception):
    """A change request may or may not have applied (lost reply, conflict, provider error).

    Inspect the object before any other change; the request's effect cannot be assumed either way.
    """

    def __init__(self, uri: str, reason: str | None = None) -> None:
        self.uri = uri
        self.reason = reason
        super().__init__(f"Storage outcome unknown: {uri}")


class DestinationExists(Exception):
    """A create-only copy found its destination already occupied; nothing was written there."""

    def __init__(self, uri: str) -> None:
        self.uri = uri
        super().__init__(f"Storage destination already exists: {uri}")


# Metadata keys only bioAF writes, on create-only publication: a source's (or a client's) values for
# them are never carried to a destination, so they can serve as evidence of which File, organization
# and upload an object was published for.
RESERVED_OWNER_METADATA = (
    "bioaf-file-uuid",
    "bioaf-organization-id",
    "bioaf-upload-id",
    "bioaf-session-id",
    "bioaf-output-path",
    "bioaf-source-version",
)


def shutdown_capture_metadata(session_id: int) -> dict[str, str]:
    """The metadata a Work Node's own shutdown capture writes with each object (its startup script). An
    object under a session's prefix is registered as a late write only when it carries these."""
    return {"bioaf-capture": "shutdown", "bioaf-capture-session": str(int(session_id))}


def owner_metadata(source: dict[str, str] | None, authoritative: dict[str, str] | None) -> dict[str, str]:
    """A destination's metadata: the source's unrelated keys, then the server's authoritative keys."""
    merged = {k: v for k, v in (source or {}).items() if k not in RESERVED_OWNER_METADATA}
    merged.update(authoritative or {})
    return merged


# Bounded read size for whole-object digests (one active digest per process by default).
DIGEST_CHUNK_BYTES = 8 * 1024 * 1024

# The largest object bioAF streams from a forward-only source (a URL import output), on every provider
# (owner decision 2026-12-04): S3's 10,000 multipart parts x the largest part bioAF holds in memory
# (128 MiB, so two concurrent imports stay well inside the backend's memory). 1.22 TiB. An application
# ceiling, not a provider limit: S3 and GCS objects can be larger.
MAX_STREAM_UPLOAD_BYTES = 10_000 * 128 * 1024 * 1024


def immutable_version(version: str) -> bool:
    """Whether an ``ObjectIdentity.version`` names immutable bytes: a GCS generation, an S3 version ID or the
    local store's inode stamp (an S3 ETag alone does not: a later write can reuse the key)."""
    return version.startswith(("generation:", "versionid:", "local:"))


class ObjectIdentity(BaseModel):
    """One exact stored object: its size, its version identity, and a trustworthy native MD5 if any.

    ``version`` is opaque and backend-specific (``versionid:<id>`` or ``etag:<etag>`` on S3,
    ``generation:<n>`` on GCS, ``local:<dev>:<ino>:<mtime_ns>:<size>`` on a filesystem). A digest is
    evidence only for the version it was computed from. ``native_md5`` is lowercase hex, set only
    when the provider's digest is of the whole final object; otherwise an expectation must stream.
    """

    uri: str
    size_bytes: int
    version: str
    native_md5: str | None = None


class ObjectObservation(BaseModel):
    """One object version's identity together with the custom metadata of that same version."""

    identity: ObjectIdentity
    metadata: dict[str, str] = Field(default_factory=dict)


class CurrentObject(BaseModel):
    """An object's current bytes, from one read, with the condition that names exactly that version.

    ``condition`` is opaque and backend-specific (``etag:<etag>`` on S3, ``generation:<n>`` on GCS,
    ``local:...`` on a filesystem): it is what ``delete_current`` holds the current name to.
    """

    uri: str
    data: bytes
    condition: str


class ObjectDigest(BaseModel):
    """A whole-object digest observed by bioAF: ``provider`` (trusted native) or ``streamed``."""

    uri: str
    algorithm: str = "md5"
    hex: str
    size_bytes: int
    version: str
    method: str


class ObjectMetadata(BaseModel):
    """Metadata for a single stored object (size/checksum without downloading)."""

    uri: str
    size_bytes: int | None = None
    md5_hash: str | None = None
    content_type: str | None = None
    storage_class: str | None = None
    updated: str | None = None
    provider_details: dict = Field(default_factory=dict)
    # Custom metadata written with the object (``upload_file``/``upload_filename`` ``metadata``); empty when none.
    metadata: dict[str, str] = Field(default_factory=dict)


# Custom object metadata every backend can carry unchanged: S3 lowercases keys and allows 2 KiB in all, and
# GCS and HTTP headers take printable ASCII.
_METADATA_KEY = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_METADATA_VALUE_MAX = 1024
_METADATA_TOTAL_MAX = 2048


def validate_object_metadata(metadata: dict[str, str] | None) -> dict[str, str] | None:
    """The metadata unchanged, or ``ValidationError`` before anything is written."""
    if metadata is None:
        return None
    if not isinstance(metadata, dict):
        raise ValidationError("Object metadata must be a mapping of strings")
    total = 0
    for key, value in metadata.items():
        if not isinstance(key, str) or not _METADATA_KEY.match(key):
            raise ValidationError("Object metadata keys are lowercase letters, digits and hyphens")
        if not isinstance(value, str) or len(value) > _METADATA_VALUE_MAX or not all(" " <= c <= "~" for c in value):
            raise ValidationError(f"Object metadata value for {key} must be printable ASCII up to 1024 characters")
        total += len(key) + len(value)
    if total > _METADATA_TOTAL_MAX:
        raise ValidationError("Object metadata is larger than 2 KiB")
    return dict(metadata)


class StoredObject(BaseModel):
    """A single output object recorded after collect_outputs."""

    filename: str
    storage_uri: str
    size_bytes: int | None = None
    md5_hash: str | None = None
    provider_details: dict = Field(default_factory=dict)
    # When the current live object was uploaded or finalized (aware UTC): GCS creation time, S3
    # last modification, the local store's destination mtime. None when the backend did not say.
    uploaded_at: datetime | None = None


class ObjectVersionKind(str, Enum):
    """What one entry of a versioned listing is."""

    OBJECT = "object"  # stored bytes: the current object or a historical (noncurrent) version
    DELETE_MARKER = "delete_marker"  # an S3 marker hiding a key; it holds no bytes


class ObjectVersion(BaseModel):
    """One deletable entry of a versioned listing (versioned storage teardown).

    ``version`` is opaque and adapter-owned, and always names exactly one entry: ``generation:<n>``
    on GCS, ``versionid:<id>`` on S3 (``versionid:null`` for an object written while versioning was
    off), ``local:current`` on the local store. Unlike ``ObjectIdentity.version`` it is never an
    ``etag:`` observation, which cannot target a deletion. ``is_latest`` is the provider's answer
    at listing time: the entry a read of the key returns (or, for a marker, hides it).

    ``etag`` and ``modified_at`` are what the provider listed for the entry, where it reports them.
    ``incarnation_bound`` is False when ``version`` could name an entry of a different bucket with the
    same name (S3's ``versionid:null``): the adapter reads such an entry back before deleting it, and
    callers delete it only on its own, right after rechecking the bucket's ownership.
    """

    uri: str
    version: str
    kind: ObjectVersionKind
    size_bytes: int | None = None
    is_latest: bool
    etag: str | None = None
    modified_at: datetime | None = None
    incarnation_bound: bool = True


class ObjectVersionPage(BaseModel):
    """One page of a versioned listing; ``next_page_token`` None means the listing is exhausted."""

    versions: list[ObjectVersion] = Field(default_factory=list)
    next_page_token: str | None = None


class VersionDeleteOutcome(str, Enum):
    DELETED = "deleted"  # confirmed gone, including already absent
    REFUSED = "refused"  # the provider declined (retention, object lock, permission); still stored
    UNKNOWN = "unknown"  # the call failed or its answer was lost: it may or may not be gone


class VersionDeleteResult(BaseModel):
    version: ObjectVersion
    outcome: VersionDeleteOutcome
    # The provider's error code (never its message, which can carry URLs).
    reason: str | None = None


class SignedDownload(BaseModel):
    """A time-limited GET link and the moment it stops working (never later than the real expiry)."""

    url: str
    expires_at: datetime


class BucketMetrics(BaseModel):
    name: str
    size_gb: float | None = None
    object_count: int | None = None
    storage_class: str | None = None
    cost_monthly_usd: float | None = None


class StorageMetrics(BaseModel):
    buckets: list[BucketMetrics] = Field(default_factory=list)
    total_size_gb: float = 0.0
    total_cost_monthly_usd: float = 0.0
    provider_details: dict = Field(default_factory=dict)


class BucketAdminMetrics(BaseModel):
    """Rich per-bucket admin view: size, lifecycle, versioning, creation time.

    Distinct from the coarse cost-oriented ``BucketMetrics`` (which the storage
    dashboard aggregates). Backend-neutral: the GCS adapter populates it from the
    google-cloud-storage client, an S3 adapter from boto3 later. ``lifecycle_summaries``
    are already-formatted, cloud-agnostic human strings so the service layer never
    parses a backend-specific rule shape.
    """

    size_bytes: int = 0
    object_count: int = 0
    storage_class: str = "STANDARD"
    versioning_enabled: bool = False
    lifecycle_summaries: list[str] = Field(default_factory=list)
    created_at: str | None = None


# --- Notebook sessions -------------------------------------------------------


class SessionInfo(BaseModel):
    """Returned from launch_session: how to reach a freshly-launched session, and what was created.

    The workload fields are the launch's verified create result: the names, the UIDs the API server
    returned, and the cluster instance the creates went through. Application identity decisions read
    these, never ``provider_details``.
    """

    session_id: str
    status: ServiceState
    access_url: str | None = None
    session_type: str | None = None
    created_at: str | None = None
    pod_name: str | None = None
    namespace: str | None = None
    pod_uid: str | None = None
    service_uid: str | None = None
    # The session's own Secrets as created (the Jupyter access Secret; the key Secret, key mode only).
    access_secret_uid: str | None = None
    key_secret_uid: str | None = None
    cluster_instance: str | None = None
    home_prefix: str | None = None
    provider_details: dict = Field(default_factory=dict)


# What a status read established about the session's own Pod: ``owned`` (the verified Pod answered),
# ``absent`` (a 404 from the recorded cluster), ``foreign`` (something else holds the name),
# ``cluster_changed`` / ``cluster_unknown`` (the client is not, or cannot be shown to be, on the recorded
# cluster), ``unbound`` (no recorded identity to read it by). Only ``owned`` and ``absent`` prove anything.
PodState = Literal["owned", "absent", "foreign", "cluster_changed", "cluster_unknown", "unbound"]


class LaunchIncomplete(Exception):
    """A launch that created some of its objects and then failed (an accepted create whose reply and read-back
    were lost). ``info`` names what exists (the Pod's name and UID, the Secrets' UIDs, the cluster instance, the
    home). The adapter deletes nothing: the application records the identity and its shared, claimed cleanup
    decides. The one partial-launch contract: ``ViewerLaunchIncomplete`` is the same result for a viewer."""

    def __init__(self, info: "SessionInfo", message: str = "the launch did not finish"):
        super().__init__(message)
        self.info = info


class SessionStatus(BaseModel):
    """Returned from get_session_status / list_sessions items."""

    session_id: str
    status: ServiceState
    access_url: str | None = None
    session_type: str | None = None
    user_id: str | None = None
    pod_state: PodState | None = None
    pod_name: str | None = None
    pod_uid: str | None = None
    # A reserved workload not created yet (the launch request may still be creating it).
    workload_missing: bool = False
    # Why it failed (a failed status) or what it is waiting on (a starting one), safe to show.
    failure_reason: str | None = None
    failure_message: str | None = None
    waiting_reason: str | None = None
    waiting_message: str | None = None
    provider_details: dict = Field(default_factory=dict)


class ExposureObservation(BaseModel):
    """A verified read of a notebook session's Service for containment (``inspect_exposure``).

    ``exposed``: True a public listener, False none, None unreadable or not provably the session's own.
    ``contained``: the operator's apply changed the session's own Service to ClusterIP. ``relaunch_needed``:
    its Pod may hold the namespace's Kubernetes credential (save and relaunch)."""

    exposed: bool | None
    contained: bool = False
    relaunch_needed: bool = True
    detail: str = ""


class OwnedIdentity(BaseModel):
    """What a verified read of a record's names found on its cluster (``read_owned_identity``).

    ``bound``: objects that carry the session's identity, with their UIDs (a UID already recorded must
    match). ``nothing``: none of them exists on the read cluster. ``foreign``: something under the names
    is not the session's. ``unreadable``: the cluster could not be read, or is not the recorded one.
    """

    state: Literal["bound", "nothing", "foreign", "unreadable"]
    cluster_instance: str | None = None
    # The name the Pod was read under (with ``pod_uid``), for a record whose launch never recorded it.
    pod_name: str | None = None
    pod_uid: str | None = None
    service_uid: str | None = None
    access_secret_uid: str | None = None
    key_secret_uid: str | None = None


class NotebookWorkload(BaseModel):
    """The provider resources one interactive notebook session owns, as recorded by bioAF.

    Every lifecycle action (readiness, cleanup) addresses exactly these names and checks the
    live objects still carry this session's identity before acting on them.
    """

    model_config = {"frozen": True}

    session_id: int
    user_id: int
    session_type: str
    namespace: str
    pod_name: str
    service_name: str
    # Checked against the live objects' organization label when they carry one (newer launches).
    organization_id: int | None = None
    # The cluster instance the session was reserved on (``GkeConnection.instance_of``); None for
    # records that predate it. An adapter never acts on it through a client for another instance.
    cluster_instance: str | None = None
    # The Pod's UID as created (None for older records): a Pod under the name with any other UID is a
    # replacement, never exec'd into or deleted.
    pod_uid: str | None = None
    # The Service's UID as created (None for older records): the same rule for the Service.
    service_uid: str | None = None
    # The session's own Secrets' UIDs as created (None for older records, or none created): each Secret is deleted
    # only under its recorded UID (``key_secret.secret_owned``), or as owned by nothing but the recorded Pod.
    access_secret_uid: str | None = None
    key_secret_uid: str | None = None
    # Only recorded UIDs prove ownership: an object whose UID was never recorded is not adopted by its
    # labels (set when the launch outcome is known and no late-launch window is open).
    strict: bool = True


ReleaseState = Literal["absent", "terminating", "failed", "blocked", "unrecorded"]


class ResourceRelease(BaseModel):
    """One resource's release outcome.

    ``absent``: confirmed gone. ``terminating``: deletion accepted, not yet gone. ``failed``: not
    released this time (read or delete error); retry. ``blocked``: a confirmed conflict (another owner's
    labels, or a UID other than the one recorded), never deleted automatically. ``unrecorded``: an object
    carrying the session's labels whose UID was never recorded: not proven the session's, not a conflict
    either (a launch's late object, adopted inside its window); never deleted while unrecorded.
    """

    state: ReleaseState
    detail: str | None = None


class WorkloadRelease(BaseModel):
    pod: ResourceRelease
    service: ResourceRelease
    # The Jupyter access Secret (RStudio has none). A Secret under the name that is not this
    # session's is reported (``blocked``) but never deleted and does not hold the session's cleanup;
    # one that could not be released yet keeps it pending.
    secret: ResourceRelease = ResourceRelease(state="absent")
    # The session's own key Secret (key mode only), under the same rule as the access Secret.
    key_secret: ResourceRelease = ResourceRelease(state="absent")

    @property
    def complete(self) -> bool:
        return (
            self.pod.state == "absent"
            and self.service.state == "absent"
            and self.secret.state in ("absent", "blocked")
            and self.key_secret.state in ("absent", "blocked")
        )

    @property
    def blocked(self) -> bool:
        return "blocked" in (self.pod.state, self.service.state)

    @property
    def unrecorded(self) -> bool:
        """Something under the session's names carries its labels but no recorded UID (its Secrets included)."""
        return "unrecorded" in (self.pod.state, self.service.state, self.secret.state, self.key_secret.state)

    def as_cleanup(self, at: datetime) -> dict:
        """The raw ``provider_metadata.lifecycle.cleanup`` record for this outcome (an unrecorded object is not
        a conflict: pending). Services interpret it through ``notebook_lifecycle.release_outcome``."""
        state = "complete" if self.complete else "blocked" if self.blocked else "pending"
        record = {"state": state, "pod": self.pod.state, "service": self.service.state, "updated_at": at.isoformat()}
        if self.secret.state != "absent":
            record["secret"] = self.secret.state
        if self.key_secret.state != "absent":
            record["key_secret"] = self.key_secret.state
        return record


# --- Work-node VMs -----------------------------------------------------------


class VmInfo(BaseModel):
    instance_name: str
    status: ServiceState
    zone: str | None = None
    access_url: str | None = None
    created_at: str | None = None
    provider_details: dict = Field(default_factory=dict)


class VmStatus(BaseModel):
    instance_name: str
    status: ServiceState
    zone: str | None = None
    external_ip: str | None = None
    session_id: str | None = None
    user_id: str | None = None
    provider_details: dict = Field(default_factory=dict)


# What a notebook termination found about the owed save (``TerminationResult.save_outcome``). The BAL reports it;
# the one application owner (``notebook_lifecycle.record_outcome``) decides the consequences, retry accounting
# included. ``client_unavailable``: no verified client for the recorded cluster (a refresh that failed, a client on
# another cluster, no recorded cluster), so nothing ran; ``ownership_unverified``: the Pod's ownership could not be
# read, so nothing (more) ran; ``pod_replaced``: the Pod under the name is not the session's; ``save_failed``: a save
# step ran and failed (or the save had nowhere to go); ``save_unknown``: a save step ran and its result could not be
# read, or its files could not be recorded; ``confirmed``: every save step succeeded and was recorded (a release
# that failed after it is reported in ``release``); ``pod_gone``: the Pod was absent before an owed save;
# ``not_owed``: no save was owed.
SaveOutcome = Literal[
    "client_unavailable",
    "ownership_unverified",
    "pod_replaced",
    "save_failed",
    "save_unknown",
    "confirmed",
    "pod_gone",
    "not_owed",
]


class TerminationResult(BaseModel):
    """Returned from terminate_vm / terminate_session: the stopped resource and
    any outputs synced to storage on the way down."""

    status: ServiceState = ServiceState.STOPPED
    output_files: list[StoredObject] = Field(default_factory=list)
    output_prefix: str = ""
    provider_details: dict = Field(default_factory=dict)
    # Notebook termination evidence (application decisions read these, never provider_details): ``save_outcome``
    # (above; None when a backend reported none: read as ``save_unknown``); ``release``: what was released;
    # ``home_recovery_prefix``: the home was saved beside the user's home (its restore was never confirmed).
    save_outcome: SaveOutcome | None = None
    release: WorkloadRelease | None = None
    home_recovery_prefix: str | None = None
    # Views of ``save_outcome``, never decided from: ``saved`` (confirmed, none owed or the Pod already gone; the
    # interactive service reports its own settled value here), ``save_failed`` (a save ran and was not confirmed),
    # ``pod_gone_before_save`` and ``ownership_unverified``. A result built from them alone (an older backend, a
    # test double) is read into ``save_outcome`` once, here.
    saved: bool = False
    save_failed: bool = False
    pod_gone_before_save: bool = False
    ownership_unverified: bool = False
    # None when the resource was saved (if a save was owed) and its deletion confirmed. Otherwise
    # the bounded reason the resource was kept: "save_failed" (running, files not saved),
    # "delete_unconfirmed" (files saved, deletion not confirmed) or "state_unknown".
    stop_failure: str | None = None

    @model_validator(mode="after")
    def _one_save_outcome(self) -> "TerminationResult":
        outcome = self.save_outcome
        if outcome is None:
            if self.pod_gone_before_save:
                outcome = "pod_gone"
            elif self.ownership_unverified:
                outcome = "ownership_unverified"
            elif self.save_failed:
                outcome = "save_failed"
            elif self.saved:
                outcome = "confirmed"
        if outcome is not None:
            object.__setattr__(self, "save_outcome", outcome)
            object.__setattr__(self, "pod_gone_before_save", outcome == "pod_gone")
            object.__setattr__(self, "ownership_unverified", outcome == "ownership_unverified")
            object.__setattr__(self, "save_failed", outcome in ("save_failed", "save_unknown"))
            object.__setattr__(self, "saved", self.saved or outcome in ("confirmed", "not_owed", "pod_gone"))
        return self


class NodeReportResult(BaseModel):
    """Returned from work_node_contact.read_report (plan 03.5D): the outcome of one Work Node report attempt.

    ``outcome`` is "reported" only for an authenticated, well-formed reply from the recorded
    instance. Otherwise: "unreachable" (not running, no address, transport failure or timeout),
    "untrusted" (server key or credential refused), "malformed" (reply outside the known shape),
    "mismatch" (the recorded instance is gone or replaced) or "unavailable" (the provider could not
    answer, or this installation cannot report).
    """

    outcome: str
    ssh_policy_status: str | None = None
    # Sanitized evidence of the verified connection (server SSH version, cipher, MAC); only for "reported".
    transport: dict | None = None


# --- Cellxgene ---------------------------------------------------------------


class ViewerWorkload(BaseModel):
    """What one cellxgene publication attempt created (or would create) on its cluster.

    ``attempt`` is None for a publication from before attempts were recorded: its resources are then
    recognized by the managed and publication labels under the recorded names (verified legacy
    ownership), never by a name alone. UIDs, when recorded, must match before anything is deleted.
    """

    model_config = {"frozen": True}

    publication_id: int
    organization_id: int | None = None
    attempt: str | None = None
    namespace: str
    deployment_name: str
    service_name: str
    deployment_uid: str | None = None
    service_uid: str | None = None
    key_secret_uid: str | None = None
    cluster_instance: str | None = None
    # The dataset object version the viewer stages (pinned), recorded at publish.
    dataset_version: str | None = None
    # Verification by recorded identity: with ``strict`` (the default) an object under the viewer's names is its own
    # only under the UID recorded for it. Only discovery (adoption after a lost create reply, identity recovery) reads
    # with ``strict`` False, and records UIDs before anything acts on them. A release ignores it: delete authority is
    # always the recorded UID (an object carrying the labels but no recorded UID is ``unrecorded``, never deleted).
    strict: bool = True


ViewerPhase = Literal["absent", "starting", "ready", "foreign", "unknown"]
ViewerFailure = Literal["scheduling", "image_pull", "init_download", "application"]


class ViewerObservation(BaseModel):
    """One read of a viewer's resources. ``unknown`` means the read could not finish (never absent)."""

    phase: ViewerPhase
    failure: ViewerFailure | None = None
    detail: str | None = None
    address: str | None = None
    deployment_uid: str | None = None
    service_uid: str | None = None
    service_present: bool = False


class ViewerRelease(BaseModel):
    """A viewer release outcome: each resource on its own, complete only when all are confirmed gone."""

    deployment: ResourceRelease
    service: ResourceRelease
    pods: ResourceRelease = ResourceRelease(state="absent")
    # The attempt's own key Secret (key mode only).
    key_secret: ResourceRelease = ResourceRelease(state="absent")

    def _all(self) -> tuple[ResourceRelease, ...]:
        return (self.deployment, self.service, self.pods, self.key_secret)

    @property
    def complete(self) -> bool:
        return all(r.state == "absent" for r in self._all())

    @property
    def blocked(self) -> bool:
        return any(r.state == "blocked" for r in self._all())

    @property
    def failed(self) -> bool:
        return any(r.state == "failed" for r in self._all())

    @property
    def unrecorded(self) -> bool:
        """Something under the viewer's names carries its labels but no recorded UID: never deleted."""
        return any(r.state == "unrecorded" for r in self._all())

    @property
    def retryable(self) -> bool:
        """Something of the viewer can still be released (a read or delete failed, or a deletion is not confirmed
        yet): its obligation stays open whatever conflict another resource has."""
        return any(r.state in ("failed", "terminating") for r in self._all())

    def summary(self) -> dict:
        return {k: getattr(self, k).state for k in ("deployment", "service", "pods", "key_secret")}


class ViewerService(BaseModel):
    """A managed Service found in the viewer namespace (a teardown inventory entry)."""

    name: str
    uid: str | None = None
    service_type: str | None = None
    publication_id: int | None = None
    attempt: str | None = None
    organization_id: int | None = None
    selector: dict = Field(default_factory=dict)
    # The provider's own Service rule: it selects exactly its publication's viewer (normalized for the service).
    selects_viewer: bool = False


class ViewerObjectRead(BaseModel):
    """One viewer resource as read for identity discovery: ``owned`` (it carries the viewer's complete identity;
    ``uid`` is its UID), ``absent``, ``foreign`` (something else under the name) or ``unknown`` (unreadable now)."""

    state: str
    uid: str | None = None


class ViewerIdentityRead(BaseModel):
    """Each viewer resource read once, on ``cluster_instance`` (the verified cluster the reads came from)."""

    cluster_instance: str | None = None
    deployment: ViewerObjectRead
    service: ViewerObjectRead
    key_secret: ViewerObjectRead


class ViewerInventory(BaseModel):
    """A teardown inventory: the managed viewer Services found, and the cluster instance they were listed on.

    An empty list describes only ``cluster_instance``: it proves nothing about any other cluster."""

    cluster_instance: str | None = None
    services: list[ViewerService] = Field(default_factory=list)


class CellxgeneInstance(BaseModel):
    publication_id: int
    status: ServiceState
    access_url: str | None = None
    # The verified create result: the UIDs the API server returned and the cluster instance they are on.
    deployment_uid: str | None = None
    service_uid: str | None = None
    key_secret_uid: str | None = None
    cluster_instance: str | None = None
    provider_details: dict = Field(default_factory=dict)


class ViewerLaunchIncomplete(Exception):
    """A viewer deploy that created some of its objects and then failed (``LaunchIncomplete``'s contract for a
    viewer): ``info`` carries exactly the UIDs the API server returned for what was created (the key Secret, the
    Deployment) and the cluster instance the creates went to. The adapter deletes nothing; the application records
    these identities, and its cleanup releases each object only under them."""

    def __init__(self, info: "CellxgeneInstance", message: str = "the viewer deploy did not finish"):
        super().__init__(message)
        self.info = info


class RegionalQuotas(dict):
    """``get_regional_quotas``'s result: quota identifier -> ``QuotaMetric``, plus what the read observed
    about the priced pool (``pool_disk_type``: the root volume type its launch configuration names, when
    asked for and unambiguous). A plain dict from a reader that observes nothing more is equally valid."""

    def __init__(self, *args, pool_disk_type: str | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.pool_disk_type = pool_disk_type


class QuotaMetric(BaseModel):
    """One regional cloud quota: what is in use, and the ceiling.

    Returned by ``ComputeProvider.get_regional_quotas`` keyed by the cloud's own
    metric name (``SSD_TOTAL_GB``, ``CPUS``, ``N2_CPUS``). The names are passed
    through rather than normalized: they are what the cloud's error messages and
    quota-increase console use, so an operator told "SSD_TOTAL_GB" can act on it
    directly.
    """

    metric: str
    usage: float
    limit: float
    # Optional evidence, all in the quota's own unit (vCPU, GB on GCE, GiB on EBS). ``pool_usage`` is the
    # pipeline pool's own reclaimable consumption already included in ``usage``, when the reader attributes it
    # from the pool's actual resources; None leaves netting to the caller (GCP: live node count x current shape).
    unit: str | None = None
    pool_usage: float | None = None
    # When ``usage`` was measured, and how ("metric", "inventory", "region").
    sampled_at: datetime | None = None
    source: str | None = None


# --- Terminal instructions (ssh_exec) ----------------------------------------


class ConnectionTarget(BaseModel):
    """The workload an authorized database record names, under the shared identity rules.

    Built only from the organization-scoped record (never from request input). ``provider_ref``
    is the recorded Job (pipeline) or Pod (notebook) name; it is None only for a notebook with no
    recorded pod, where the adapter applies its own launch naming rule to ``record_id``.
    ``namespace`` None means the adapter's launch default.
    """

    model_config = {"frozen": True}

    kind: Literal["pipeline_job", "notebook_session"]
    record_id: int
    provider_ref: str | None = None
    namespace: str | None = None
    user_id: int | None = None
    session_type: str | None = None
    # A notebook's recorded identity (the shared access decision): the live check reads only this cluster
    # instance and accepts only the Pod with this UID, under the shared Pod ownership rule (its Organization
    # label, when present, must be the session's).
    cluster_instance: str | None = None
    pod_uid: str | None = None
    organization_id: int | None = None


class ConnectionDescription(BaseModel):
    """Verified terminal instructions: what the response and audit entry both report."""

    command: str
    provider_ref: str
    pod_name: str
    namespace: str
    container: str
    context: str
    setup_guide: str


# --- direct log delivery (plan step 12) -------------------------------------------------------


class LogSinkFailure(str, Enum):
    """Why a direct log sink could not be built: the same safe category on every backend."""

    CONFIGURATION = "configuration"  # this installation's destination is not recorded
    CREDENTIALS = "credentials"  # the configured identity could not be loaded or acquired
    CLIENT = "client"  # the client library is missing or the handler could not be constructed
    TIMEOUT = "timeout"  # building the handler did not finish within its budget


class LogSinkUnavailable(Exception):
    """A direct log sink is unavailable. Carries a category and an exception class name, never provider text."""

    def __init__(self, category: LogSinkFailure, exception_type: str | None = None) -> None:
        super().__init__(f"Direct log sink unavailable ({category.value}).")
        self.category = category
        self.exception_type = exception_type


# --- in-cluster components (plan step 12) -----------------------------------------------------


class ClusterComponentState(str, Enum):
    """What a reconciliation observed for one in-cluster component."""

    CURRENT = "current"  # the desired revision is applied and observed ready where it must run
    AWAITING_NODES = "awaiting_nodes"  # applied and current, but no eligible node exists yet: delivery unobserved
    NATIVE = "native"  # the cluster platform provides it; bioAF installs nothing
    NOT_CONFIGURED = "not_configured"  # its prerequisite output is not recorded (a cluster predating the component)
    FAILED = "failed"


@dataclass(frozen=True)
class DeliveryResult:
    """What one direct-sink delivery of one record achieved (review round 2, finding 9: the one delivery contract
    every LogSinkProvider's handler returns): the sink kept it, or why not (a category, never provider text)."""

    accepted: bool
    failure: str | None = None  # "rejected" (the sink answered but kept nothing), or a send failure category


class ClusterComponentFailure(str, Enum):
    """Why a component could not be reconciled. Safe to show; carries no provider text."""

    VERSION = "version"  # the cluster version could not be read or has no pinned release
    OWNERSHIP = "ownership"  # an object of the same name exists that bioAF does not own
    OVERLAP = "overlap"  # another collector already collects the same output
    DENIED = "denied"
    UNAVAILABLE = "unavailable"  # the cluster could not be reached or answered with an error
    NOT_READY = "not_ready"  # applied, but eligible nodes did not become ready before the deadline
    TARGET_CHANGED = "target_changed"  # the cluster instance changed during the operation
    LAUNCH_AUTHORITY = "launch_authority"  # bioAF's cluster identity is not the launcher its access entry grants


class ClusterComponentResult(BaseModel):
    """Typed facts about one in-cluster component after a reconciliation pass."""

    model_config = {"frozen": True}

    component: Literal["cluster_autoscaler", "workload_log_collector"]
    state: ClusterComponentState
    failure: ClusterComponentFailure | None = None
    desired_revision: str | None = None
    observed_revision: str | None = None
    eligible_nodes: int | None = None
    ready_nodes: int | None = None
    # Whether anything was written in this pass (a second healthy pass writes nothing).
    changed: bool = False
