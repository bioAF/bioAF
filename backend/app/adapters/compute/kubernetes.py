"""Kubernetes compute adapter.

Supports local/mock mode for development and real K8s API for production.
Mode is the resolved settings.compute_mode (BIOAF_COMPUTE_MODE), fixed when the adapter is built.

When running outside the cluster (e.g., Docker Compose on a VM), the adapter
builds a K8s client from platform_config credentials (gke_cluster_endpoint,
gke_cluster_ca_cert) and a GCP access token from credential_injector
(impersonated bootstrap on vm_default installs, JSON key on legacy installs).
"""

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import logging
import os
import shlex
import threading
from types import MappingProxyType, SimpleNamespace
from typing import Any
import time
import uuid
from datetime import datetime, timedelta, timezone

from kubernetes import client
from kubernetes.client.rest import ApiException

from app.config import compute_mode_for
from app.settings_contract import ComputeMode, is_simulated
from app.adapters.base import ComputeProvider
from app.adapters.compute.head_pod import HEAD_CONTAINER
from app.adapters.compute.k8s_manifest import ManifestInputs, NextflowLaunch, build_job_manifest, builds_nextflow
from app.adapters.task_cleanup import TaskCleanupResult
from app.adapters.job_specs import (
    CustomCommandJobSpec,
    JobSpec,
    NextflowJobSpec,
    PipelinePoolCapacity,
    job_spec_from_dict,
)
from app.adapters.capabilities import ProviderCapabilities
from app.exceptions import ConnectionTargetInvalidError, ValidationError
from app.platform.nextflow_params import INTERNAL_PARAMS, parameter_argument, refuse_malformed_parameter_names
from app.platform.run_output_layout import directory_prefix, results_bucket_from_config, run_output_key
from app.platform.run_diagnostics_layout import pipeline_log_key, raw_bucket_from_config, report_key, trace_key
from app.adapters.storage.retained_text import (
    RetainedOutcome,
    RetainedText,
    read_retained_object,
    read_retained_text,
    read_retained_version,
    save_retained_text,
)
from app.platform.run_diagnostics_layout import saved_log_belongs
from app.platform.node_capacity import (
    GKE_ALLOCATABLE_FALLBACK,
    GKE_MACHINE_ALLOCATABLE,
    gke_disk_allocatable_gb,
)
from app.platform.work_dir_layout import work_dir_key
from app.adapters.compute.cluster_autoscaler import build_cluster_autoscaler_manifests
from app.adapters.compute.managed_objects import ManagedObjectConflict, ManagedObjectOwnership
from app.adapters.compute.retained_logs import (
    RecordedLaunch,
    RetainedBinding,
    RetainedLogLimits,
    RetainedLogSource,
    read_retained,
)
from app.adapters.credentials.blocking import SingleFlightBlocking
from app.adapters.kubernetes.cluster_location import (
    DISCOVERY_TIMEOUT_SECONDS,
    LOCATION_KEY,
    ClusterLocationUnknown,
    find_gke_cluster_location,
    gke_cluster_path,
    resolve_gke_cluster_location,
)
from app.adapters.kubernetes.connection import GkeConnection, k8s_call
from app.adapters.kubernetes.service_account import (
    ServiceAccountBindingError,
    confirm_service_account_annotations,
    ensure_service_account_annotations,
)
from app.adapters.models import (
    ClusterComponentFailure,
    ClusterComponentResult,
    ClusterComponentState,
    ConnectionDescription,
    ConnectionTarget,
    ClusterDetail,
    ClusterMetrics,
    ClusterProbe,
    ClusterStatus,
    CostEstimate,
    JobProgress,
    JobStatus,
    JobSubmitResult,
    NodePoolMetrics,
    NodePoolStatus,
    ObjectIdentity,
    ProcessInfo,
    StorageObjectNotFound,
    TerminationReason,
    to_job_state,
    QuotaMetric,
)
from app.pipeline import nextflow_trace

logger = logging.getLogger("bioaf.adapters.compute.k8s")

DEFAULT_PIPELINE_NAMESPACE = "bioaf-pipelines"

_JOB_STATUS_KEYS = {
    "job_id",
    "status",
    "started_at",
    "completed_at",
    "created_at",
    "exit_code",
    "termination_reasons",
}


def _job_submit_result_from_dict(d: dict) -> JobSubmitResult:
    ec = d.get("estimated_cost")
    return JobSubmitResult(
        job_id=d["job_id"],
        status=to_job_state(d.get("status")),
        estimated_cost=CostEstimate(**ec) if isinstance(ec, dict) else ec,
        provider_details={k: v for k, v in d.items() if k not in {"job_id", "status", "estimated_cost"}},
    )


def _job_status_from_dict(d: dict) -> JobStatus:
    return JobStatus(
        job_id=str(d.get("job_id", "")),
        status=to_job_state(d.get("status")),
        started_at=d.get("started_at"),
        completed_at=d.get("completed_at"),
        created_at=d.get("created_at"),
        exit_code=d.get("exit_code"),
        termination_reasons=[TerminationReason(**r) for r in d.get("termination_reasons", [])],
        provider_details={k: v for k, v in d.items() if k not in _JOB_STATUS_KEYS},
    )


def _on_eks() -> bool:
    """Whether this installation's managed cluster is EKS (the cloud-resolved cluster backend)."""
    from app.platform.cloud_provider import backend_for

    return backend_for("cluster_auth") == "eks"


# Every pipeline Job carries its run's id under this label (k8s_manifest).
PIPELINE_RUN_LABEL = "bioaf.io/pipeline-run"

# Bounds on the optional GKE Cloud Logging read: Cloud Logging keeps container logs 30 days.
CLOUD_LOGGING_LOOKBACK_DAYS = 30
CLOUD_LOGGING_PAGE_SIZE = 1000
CLOUD_LOGGING_MAX_ENTRIES = 200_000
CLOUD_LOGGING_MAX_BYTES = 64 * 1024 * 1024
# The whole read, every page included; the run page falls back to the saved log when it is exceeded.
CLOUD_LOGGING_DEADLINE_SECONDS = 30.0


def _select_head_pod(pods, job_uid: str | None, job_id: str):
    """The one head pod a diagnostic may attribute to the Job, or None.

    With the verified Job UID, only pods that Job controls count, by the one head pod rule
    (``head_pod.is_head_of``: that Job, by name and UID, is the single controller, and the pod has a name and UID); two
    candidate pods are
    ambiguous and neither is used (shared by the live log read, the capture and status polling).
    """
    from app.adapters.compute.head_pod import is_head_of

    candidates = list(pods)
    if job_uid is not None:
        # The complete expected identity (review round 5, finding 6): the Job's name and UID, and the pod's own.
        candidates = [p for p in candidates if is_head_of(p.metadata, job_id, job_uid)]
    if len(candidates) > 1:
        logger.warning("More than one pod claims job %s; none is attributed", job_id)
        return None
    return candidates[0] if candidates else None


def _ended_containers(pod) -> list[str]:
    """The names of ``pod``'s containers that have a termination record (their exit evidence)."""
    return [
        cs.name
        for cs in (getattr(getattr(pod, "status", None), "container_statuses", None) or [])
        if getattr(getattr(cs, "state", None), "terminated", None)
    ]


def _configured_value(value: object) -> str:
    """A recorded configuration value as a string ("" for absent, blank or the stored "null")."""
    text = value.strip() if isinstance(value, str) else ""
    return "" if text == "null" else text


# Retained reads outstanding at once, abandoned ones included (a worker keeps its slot until it settles).
RETAINED_READ_WORKERS = 4
_RETAINED_READS = threading.BoundedSemaphore(RETAINED_READ_WORKERS)
_RETAINED_READERS = SingleFlightBlocking("retained-log-read")

LOG_COLLECTOR_ROLLOUT_SECONDS = 120.0
LOG_COLLECTOR_POLL_SECONDS = 2.0
# How long a new or repaired admission policy may take to be enforced (the API server's admission informer picks it
# up within seconds) before the collector is configured from its binding's UID.
LOG_COLLECTOR_ENFORCEMENT_SECONDS = 60.0


class ClusterComponentOwnership(Exception):
    """An object with a component's name exists that bioAF does not manage; nothing was written."""


class _CollectorOwnership(Exception):
    """An object with a collector object's name exists that bioAF does not manage."""


class _CollectorOverlap(Exception):
    """Another collector already reads this cluster's container logs."""


def _owned_by_collector(obj) -> bool:
    from app.adapters.compute import log_collector as lc

    labels = getattr(getattr(obj, "metadata", None), "labels", None) or {}
    return labels.get("bioaf.io/managed") == "true" and labels.get("bioaf.io/component") == lc.COMPONENT


def _foreign_collector(daemon_set) -> bool:
    """A DaemonSet bioAF does not manage that mounts the node's container logs."""
    if _owned_by_collector(daemon_set):
        return False
    spec = getattr(getattr(daemon_set.spec, "template", None), "spec", None)
    for volume in getattr(spec, "volumes", None) or []:
        host = getattr(volume, "host_path", None)
        if host is not None and str(getattr(host, "path", "")).rstrip("/") in (
            "/var/log/containers",
            "/var/log/pods",
            "/var/log",
        ):
            return True
    return False


def _verified_binding(admission) -> str:
    """The launch authority: bioAF's admission policy binding's UID when the binding is bioAF's (its ownership
    labels) and binds bioAF's policy with Deny, else "" (no binding, or not one bioAF can rely on). The one
    verification the collector's reconcile and every launch use. Blocking."""
    from app.adapters.compute import log_collector as lc
    from app.adapters.compute import managed_objects

    try:
        binding = managed_objects.plain(admission.read_validating_admission_policy_binding(lc.POLICY_NAME))
    except ApiException as exc:
        if exc.status == 404:
            return ""
        raise
    metadata, spec = binding.get("metadata") or {}, binding.get("spec") or {}
    labels = metadata.get("labels") or {}
    if labels.get("bioaf.io/managed") != "true" or labels.get("bioaf.io/component") != lc.COMPONENT:
        return ""
    if spec.get("policyName") != lc.POLICY_NAME or "Deny" not in (spec.get("validationActions") or []):
        return ""
    if spec.get("matchResources"):
        return ""  # narrowed to some resources: not the effective scope the policy needs (review round 2)
    uid = metadata.get("uid")
    return uid if isinstance(uid, str) else ""


def _remaining(deadline: float) -> float:
    """Seconds left before ``deadline`` (``time.monotonic()``); zero or less once it has passed."""
    return deadline - time.monotonic()


def _bounded_timeout(left: float) -> tuple[float, float]:
    """A request's (connect, read) timeout within the ``left`` seconds of its operation's budget."""
    return (min(10.0, left), min(30.0, left))


def _job_probe_client(handle, user: str):
    """A BatchV1Api on a private client of the handle's own cluster (``private_client``: the connection's request
    policy; review round 4, finding 8), impersonating ``user`` (a non-launcher), for the Job enforcement probe. The
    backend's identity may impersonate (cluster admin); nothing is persisted (dry run). The caller closes
    ``.api_client``; the impersonation never reaches the shared client."""
    from app.adapters.kubernetes.connection import private_client

    probe = private_client(_bound_api(handle, lambda api_client: api_client))
    # Only the probe's own impersonation: any the shared client carries (its groups included) would make the probe
    # a launcher, whose Job the policy admits.
    for name in [h for h in probe.default_headers if h.lower().startswith("impersonate-")]:
        del probe.default_headers[name]
    probe.set_default_header("Impersonate-User", user)
    return client.BatchV1Api(api_client=probe)


def _policy_enforced(handle, namespace: str) -> bool:
    """Whether the API server enforces bioAF's admission policy in ``namespace`` now, for everything an export
    relies on (review round 3, finding 3): server-side dry runs (persisting nothing) of a pod that claims a Job's
    ownership with the head container, and of a Job created by the pipeline runner (not a launcher), must both be
    refused by that policy. Polled until ``LOG_COLLECTOR_ENFORCEMENT_SECONDS``. Blocking."""
    from app.adapters.compute import log_collector as lc

    runner = f"system:serviceaccount:{namespace}:{PIPELINE_RUNNER_SERVICE_ACCOUNT}"
    job = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"generateName": "bioaf-enforcement-probe-", "namespace": namespace},
        "spec": {
            "template": {
                "spec": {"restartPolicy": "Never", "containers": [{"name": lc.HEAD_CONTAINER, "image": lc.IMAGE}]}
            }
        },
    }

    def refused(create) -> bool:
        try:
            create()
        except ApiException as exc:
            return exc.status in (400, 403, 422) and lc.POLICY_NAME in str(exc.body or exc.reason or "")
        return False

    probe = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "generateName": "bioaf-enforcement-probe-",
            "namespace": namespace,
            "ownerReferences": [
                {
                    "apiVersion": "batch/v1",
                    "kind": "Job",
                    "name": "bioaf-enforcement-probe",
                    "uid": "00000000-0000-0000-0000-000000000000",
                    "controller": True,
                }
            ],
        },
        "spec": {"restartPolicy": "Never", "containers": [{"name": lc.HEAD_CONTAINER, "image": lc.IMAGE}]},
    }
    jobs = _job_probe_client(handle, runner)
    deadline = time.monotonic() + LOG_COLLECTOR_ENFORCEMENT_SECONDS
    try:
        # Evidence counts only within the deadline (review round 5, finding 7): no request starts once it has passed,
        # each is bounded by what remains, and an answer that arrives after it is not accepted.
        while (left := _remaining(deadline)) > 0:
            pod_refused = refused(
                lambda: handle.core.create_namespaced_pod(
                    namespace, probe, dry_run="All", _request_timeout=_bounded_timeout(left)
                )
            )
            if _remaining(deadline) <= 0:
                return False
            if pod_refused:
                left = _remaining(deadline)
                job_refused = refused(
                    lambda: jobs.create_namespaced_job(
                        namespace, job, dry_run="All", _request_timeout=_bounded_timeout(left)
                    )
                )
                if _remaining(deadline) <= 0:
                    return False
                if job_refused:
                    return True
            time.sleep(min(LOG_COLLECTOR_POLL_SECONDS, max(0.0, _remaining(deadline))))
        return False
    finally:
        close = getattr(getattr(jobs, "api_client", None), "close", None)
        if callable(close):
            close()


class _NoLaunchAuthority(Exception):
    """The bound handle is not bioAF's launcher identity (its access entry lacks the launcher group)."""


def _bound_api(handle, api_class):
    """An SDK API class on the operation's own bound API client (review round 3, finding 1). A handle without one is
    refused: the SDK's default configuration (``http://localhost``) is never used in its place."""
    api_client = getattr(handle, "api_client", None)
    if api_client is None:
        from app.adapters.kubernetes.connection import ClusterTargetMismatch

        raise ClusterTargetMismatch("the operation has no API client bound to its cluster")
    return api_class(api_client=api_client)


def _identity_groups(handle) -> list[str]:
    """The groups the bound handle authenticates with, as the API server sees them (SelfSubjectReview)."""
    review = _bound_api(handle, client.AuthenticationV1Api).create_self_subject_review(
        {"apiVersion": "authentication.k8s.io/v1", "kind": "SelfSubjectReview"}, _request_timeout=(10, 30)
    )
    user = getattr(getattr(review, "status", None), "user_info", None)
    return list(getattr(user, "groups", None) or [])


def _apply_log_collector(handle, admission, build: Callable[[str], dict]) -> tuple[bool, dict]:
    """Refuse overlap, then reconcile every collector object through the one owner (``managed_objects``).

    Every object is checked for ownership first. The admission policy and its binding are reconciled before the
    rest: the binding's UID is the launch authority the collector's projection requires (review round 2, finding 8),
    so the configuration is built from it. Blocking (run off the loop). Returns whether anything was written and the
    manifests applied.
    """
    from app.adapters.compute import log_collector as lc
    from app.adapters.compute import managed_objects

    apps = handle.apps
    if any(_foreign_collector(ds) for ds in apps.list_daemon_set_for_all_namespaces(_request_timeout=(10, 30)).items):
        raise _CollectorOverlap()
    owned = managed_objects.owned_by({"bioaf.io/managed": "true", "bioaf.io/component": lc.COMPONENT})

    def authority() -> str:
        return _verified_binding(admission)

    # An existing binding's UID builds the first phase too, so a healthy pass's manifests are the same throughout.
    current = authority()
    managed_objects.refuse_foreign(_collector_objects(handle, admission, build(current)), owned=owned)
    admission_kinds = ("ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding")
    first = [o for o in _collector_objects(handle, admission, build(current)) if o.kind in admission_kinds]
    writes = managed_objects.reconcile_managed(first, owned=owned)
    bound = authority()
    if not bound:
        raise ManagedObjectConflict("ValidatingAdmissionPolicyBinding")
    # Effective scope before trust (review round 2): the API server must be enforcing the policy before its
    # binding's UID becomes the collector's launch authority, on the first rollout and after every repair.
    if not _policy_enforced(handle, build(bound)["role"]["metadata"]["namespace"]):
        raise _NoLaunchAuthority()
    manifests = build(bound)
    writes += managed_objects.reconcile_managed(_collector_objects(handle, admission, manifests), owned=owned)
    return writes > 0, manifests


def _collector_objects(handle, admission, manifests: dict):
    """The collector's objects on one bound handle, in reconcile order."""
    from app.adapters.compute import log_collector as lc
    from app.adapters.compute import managed_objects

    core, rbac, apps = handle.core, handle.rbac, handle.apps
    ns = lc.NAMESPACE
    pipeline_ns = manifests["role"]["metadata"]["namespace"]
    M = managed_objects.ManagedObject
    objects = [
        M(
            "Namespace",
            manifests["namespace"],
            lambda: core.read_namespace(lc.NAMESPACE),
            lambda b: core.create_namespace(b),
            lambda b: core.patch_namespace(lc.NAMESPACE, b),
        ),
        M(
            "ServiceAccount",
            manifests["service_account"],
            lambda: core.read_namespaced_service_account(lc.SERVICE_ACCOUNT, ns),
            lambda b: core.create_namespaced_service_account(ns, b),
            lambda b: core.patch_namespaced_service_account(lc.SERVICE_ACCOUNT, ns, b),
        ),
        M(
            "Role",
            manifests["role"],
            lambda: rbac.read_namespaced_role(lc.NAME, pipeline_ns),
            lambda b: rbac.create_namespaced_role(pipeline_ns, b),
            lambda b: rbac.patch_namespaced_role(lc.NAME, pipeline_ns, b),
        ),
        M(
            "RoleBinding",
            manifests["role_binding"],
            lambda: rbac.read_namespaced_role_binding(lc.NAME, pipeline_ns),
            lambda b: rbac.create_namespaced_role_binding(pipeline_ns, b),
            lambda b: rbac.patch_namespaced_role_binding(lc.NAME, pipeline_ns, b),
        ),
        M(
            "ConfigMap",
            manifests["config_map"],
            lambda: core.read_namespaced_config_map(lc.NAME, ns),
            lambda b: core.create_namespaced_config_map(ns, b),
            lambda b: core.patch_namespaced_config_map(lc.NAME, ns, b),
        ),
        M(
            "ValidatingAdmissionPolicy",
            manifests["admission_policy"],
            lambda: admission.read_validating_admission_policy(lc.POLICY_NAME),
            lambda b: admission.create_validating_admission_policy(b),
            lambda b: admission.patch_validating_admission_policy(lc.POLICY_NAME, b),
        ),
        M(
            "ValidatingAdmissionPolicyBinding",
            manifests["admission_binding"],
            lambda: admission.read_validating_admission_policy_binding(lc.POLICY_NAME),
            lambda b: admission.create_validating_admission_policy_binding(b),
            lambda b: admission.patch_validating_admission_policy_binding(lc.POLICY_NAME, b),
        ),
        M(
            "DaemonSet",
            manifests["daemon_set"],
            lambda: apps.read_namespaced_daemon_set(lc.NAME, ns),
            lambda b: apps.create_namespaced_daemon_set(ns, b),
            lambda b: apps.patch_namespaced_daemon_set(lc.NAME, ns, b),
            # A repaired configuration or identity reaches the running collector (review round 2, finding 7).
            restart_for=frozenset({"ConfigMap", "ServiceAccount"}),
        ),
    ]
    return objects


_UNBOUND = object()  # a diagnostic read that bound no settings of its own


def _reaches(handle, instance: str | None) -> bool:
    """The one cluster verification rule for live diagnostic access and capture (review round 8, finding 2): the
    handle's cluster instance is known and is the one the operation's settings snapshot names. Missing evidence on
    either side never matches (two unknown clusters are not the same cluster)."""
    return bool(instance) and getattr(handle, "instance", None) == instance


@dataclass(frozen=True)
class _RawBinding:
    """One diagnostic operation's RAW destination: the storage adapter, the bucket and the cluster instance whose
    settings named it (review round 7, finding 2). Every key the operation reads or writes resolves through it."""

    storage: Any
    bucket: str
    instance: str | None

    def uri(self, key: str) -> str:
        return self.storage.build_uri(self.bucket, key)


# The settings that name the cluster a reconcile pass writes to, and the identities and inputs its manifests carry:
# the bound handle's configuration must equal the pass's snapshot on every one (review round 2, finding 3), so the
# manifests built from the snapshot are the handle's cluster's own.
_TARGET_KEYS = (
    "gke_cluster_endpoint",
    "gke_cluster_name",
    "aws_account_id",
    "aws_region",
    "cluster_autoscaler_role_arn",
    "cluster_autoscaler_image",
    "workload_log_collector_role_arn",
    "pipeline_runner_role_arn",
)


# Every client a cluster component pass uses, acquired together in one window: deploy and update through
# ``_BoundTarget``, a launch's first-use repair on the launch's own instance (review round 4, finding 6).
_COMPONENT_CLIENTS = {"core": True, "rbac": True, "apps": True, "api": True}


class _BoundTarget:
    """One reconcile pass's cluster: acquired once on first use and verified to be the configured one.

    The handle must be on the cluster instance the pass's configuration names, by the connection's own identity of
    an instance (its endpoint and CA, ``GkeConnection.instance_of``; review round 4, finding 4), and its own
    configuration must name the same identities and inputs the manifests carry; otherwise the pass writes nothing
    (``ManagedObjectConflict``: the target changed). Every caller (deploy, update, launch repair) binds through this.
    """

    def __init__(self, provider, cfg: dict, handle=None) -> None:
        self._provider = provider
        self._cfg = cfg
        self._given = handle  # an operation's own handle (a launch), verified like an acquired one
        self.handle = None

    async def __call__(self):
        if self.handle is None:
            handle = self._given or await self._provider._acquire(**_COMPONENT_CLIENTS)
            gke = self._provider._gke
            bound = getattr(handle, "config", None) or {}
            instance = getattr(handle, "instance", None)
            # Positive evidence only (review round 5, finding 3): a handle with no instance, a configuration naming no
            # instance, or a handle without its own configuration is never taken for the configured cluster. bioAF's
            # backend reaches a cluster from outside it, so a connection without an endpoint and CA is not supported
            # for managed writes.
            if (
                not instance
                or not bound
                or instance != gke.instance_of(*gke._cluster_fingerprint(self._cfg))
                or any(
                    _configured_value(bound.get(key)) != _configured_value(self._cfg.get(key)) for key in _TARGET_KEYS
                )
            ):
                from app.adapters.compute.managed_objects import ManagedObjectConflict

                raise ManagedObjectConflict("cluster")
            self.handle = handle
        return self.handle


def _retained_log_source_for(cluster_backend: str) -> RetainedLogSource | None:
    """The retained-log source for a cluster backend (None where none is configured yet)."""
    if cluster_backend == "gke":
        from app.adapters.compute.retained_logs_gke import GkeRetainedLogs

        return GkeRetainedLogs()
    if cluster_backend == "eks":
        from app.adapters.compute.retained_logs_eks import EksRetainedLogs

        return EksRetainedLogs()
    return None


def _no_logs_message(job_id: str) -> str:
    """What System Logs shows when no source answered. The same on both clouds and names no
    provider-specific source (owner-approved wording, 2026-12-14)."""
    return f"No logs available for job {job_id} (the pod is gone and no saved log was found)"


class _JobIdentityMismatch(Exception):
    """The Job under a run's recorded name belongs to another run."""


# The Kubernetes service account every pipeline Job runs as; its annotation binds it to the cloud identity.
PIPELINE_RUNNER_SERVICE_ACCOUNT = "bioaf-pipeline-runner"


class PipelineRunnerIdentityError(RuntimeError):
    """A pipeline Job could not be bound to its intended cloud identity, so it was not submitted.

    Raised before the Job exists. The launch records it like any other refused submission
    (``launch_outcome``): the run fails with the plain message and this detail goes to the server log.
    """


def _cluster_status_from_dict(d: dict) -> ClusterStatus:
    return ClusterStatus(
        controller_status=d.get("controller_status"),
        node_pools=[NodePoolStatus(**p) for p in d.get("node_pools", [])],
        total_nodes=d.get("total_nodes", 0),
        active_nodes=d.get("active_nodes", 0),
        queue_depth=d.get("queue_depth", 0),
        health=d.get("health"),
    )


def _cluster_metrics_from_dict(d: dict) -> ClusterMetrics:
    return ClusterMetrics(
        cpu_utilization_pct=d.get("cpu_utilization_pct"),
        memory_utilization_pct=d.get("memory_utilization_pct"),
        cost_burn_rate_hourly=d.get("cost_burn_rate_hourly"),
        node_pools=[NodePoolMetrics(**p) for p in d.get("node_pools", [])],
        unavailable=d.get("unavailable"),
    )


def _job_progress_from_dict(d: dict) -> JobProgress:
    return JobProgress(
        percent_complete=d.get("percent_complete", 0.0),
        processes=[ProcessInfo(**p) for p in d.get("processes", [])],
    )


def _resolve_cfg(cfg: dict, key: str, env_key: str, default: str = "") -> str:
    """Read a config value, treating the literal "null" sentinel as missing.

    Some platform_config rows are written as the string "null" when their
    upstream Terraform output was empty (see stack_deployment._set_config).
    This helper normalizes those back to "" so callers can use truthy checks.
    """
    val = cfg.get(key) or os.environ.get(env_key, "") or default
    if val == "null":
        return default
    return val


def _load_gcp_credentials(cfg: dict):
    """Return GCP credentials for the given platform_config dict.

    Routes through credential_injector so vm_default installs get
    impersonated bootstrap credentials and legacy installs get
    service_account.Credentials from the stored JSON key.
    """
    from app.adapters.credentials import credential_injector

    return credential_injector.load_gcp_credentials(cfg)


def _pod_log_to_text(value) -> str:
    """Coerce a ``read_namespaced_pod_log`` payload to ``str``.

    Newer kubernetes Python clients (>= ~31) return ``bytes`` from
    ``read_namespaced_pod_log``; older ones return ``str``. If bytes leak through
    the adapter's ``-> str`` contract, the log renders as a Python bytes repr
    (``b"...\\n..."`` with literal ``\\n``) instead of clean text. Decode
    defensively so the contract holds regardless of the installed client version.
    """
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _resolve_results_bucket(cfg: dict) -> str | None:
    """Resolve the pipeline results bucket from cluster config.

    The shared rule in ``app.platform.run_output_layout``, applied to the config
    dict the compute adapter holds (it has no DB session at job-build time).
    """
    return results_bucket_from_config(cfg)


class KubernetesComputeProvider(ComputeProvider):
    """Kubernetes compute backend with local mode for development."""

    # GCP access tokens expire after 3600s; rebuild client before that
    # GKE cluster config keys this provider reads from platform_config.
    _CONFIG_KEYS = [
        "gke_cluster_endpoint",
        "gke_cluster_ca_cert",
        "gcp_credential_source",
        "gcp_service_account_key",
        "gcp_service_account_email",
        "gcp_bootstrap_sa_email",
        "gke_cluster_name",
        "gcp_project_id",
        "gcp_region",
        # Terminal setup: the deployed GKE location and, on EKS, the account in the context alias.
        "gke_cluster_location",
        "aws_account_id",
        # aws_region lets the EKS ClusterAuth provider mint a region-correct STS
        # token; additive and ignored on GCP (the EKS endpoint/CA reuse the
        # gke_cluster_* keys above). pipeline_runner_role_arn is the AWS IRSA
        # identity the pipeline KSA is annotated with (GCP derives a GSA email
        # from project_id instead).
        "aws_region",
        # The recorded EKS identity (ARN and creation time): quota credit is attributed only to this cluster.
        "aws_eks_endpoint_snapshot",
        "pipeline_runner_role_arn",
        # The in-cluster Cluster Autoscaler's IRSA role + optional image override.
        # AWS-only: absent on GCP (GKE autoscales node pools natively), so the
        # lazy ensure below is naturally gated by this key's presence.
        "cluster_autoscaler_role_arn",
        "cluster_autoscaler_image",
        # Plan step 12: the EKS workload log collector's IRSA role.
        "workload_log_collector_role_arn",
        "raw_bucket_name",
        "results_bucket_name",
        "k8s_pipeline_machine_type",
        # The pool's node disk. Read here so the generated nextflow.config can size its
        # ephemeral-storage request against the disk the tasks will actually land on.
        "k8s_pipeline_disk_size_gb",
    ]

    def __init__(self, session_factory=None, *, mode: ComputeMode | None = None):
        self._mode = compute_mode_for(mode)
        self._gke = GkeConnection(
            config_keys=self._CONFIG_KEYS,
            session_factory=session_factory,
            invalidate_client_on_force=True,
            refresh_strategy="simple",
            skip_unused_credentials=True,
        )
        self._pod_identity_provider = None

    @property
    def _pod_identity(self):
        """The cloud-resolved PodIdentityProvider (lazy; GKE by default)."""
        if self._pod_identity_provider is None:
            from app.adapters.pod_identity import get_pod_identity_provider

            self._pod_identity_provider = get_pod_identity_provider()
        return self._pod_identity_provider

    @property
    def _session_factory(self):
        return self._gke._session_factory

    @_session_factory.setter
    def _session_factory(self, value):
        self._gke._session_factory = value

    @property
    def _cluster_config(self):
        """Cluster config is owned by the shared GKE connection."""
        return self._gke._cluster_config

    @_cluster_config.setter
    def _cluster_config(self, value):
        self._gke._cluster_config = value

    @property
    def _api_client(self):
        return self._gke._api_client

    @_api_client.setter
    def _api_client(self, value):
        self._gke._api_client = value

    @property
    def _client_created_at(self):
        return self._gke._client_created_at

    @_client_created_at.setter
    def _client_created_at(self, value):
        self._gke._client_created_at = value

    @property
    def is_local(self) -> bool:
        return is_simulated(self._mode)

    def capabilities(self) -> ProviderCapabilities:
        """Kubernetes compute supports cost estimation, autoscaling, exec,
        spot/preemption retry, and job reports.

        Simulated mode has no workload to open a shell in, so it offers no terminal access.
        """
        return ProviderCapabilities(
            cost_estimation=True,
            autoscaling=True,
            ssh_exec=not self.is_local,
            spot_retry=True,
            job_report=True,
            quota_introspection=True,
        )

    async def submit_job(self, job_spec: JobSpec) -> JobSubmitResult:
        d = await self._local_submit_job(job_spec) if self.is_local else await self._k8s_submit_job(job_spec)
        return _job_submit_result_from_dict(d)

    async def cancel_job(
        self,
        job_id: str,
        *,
        run_id: int | None = None,
        namespace: str | None = None,
        job_uid: str | None = None,
        launch_id: str | None = None,
    ) -> JobStatus:
        if self.is_local:
            d = await self._local_cancel_job(job_id)
        else:
            d = await self._k8s_cancel_job(job_id, run_id=run_id, namespace=namespace, job_uid=job_uid)
        return _job_status_from_dict(d)

    async def get_job_status(
        self,
        job_id: str,
        *,
        run_id: int | None = None,
        namespace: str | None = None,
        job_uid: str | None = None,
        launch_id: str | None = None,
    ) -> JobStatus:
        if self.is_local:
            d = await self._local_get_job_status(job_id)
        else:
            d = await self._k8s_get_job_status(job_id, run_id=run_id, namespace=namespace, job_uid=job_uid)
        return _job_status_from_dict(d)

    async def list_jobs(self, filters: dict | None = None) -> list[JobStatus]:
        items = await self._local_list_jobs(filters) if self.is_local else await self._k8s_list_jobs(filters)
        return [_job_status_from_dict(d) for d in items]

    async def get_job_logs(
        self,
        job_id: str,
        *,
        run_id: int | None = None,
        namespace: str | None = None,
        job_uid: str | None = None,
        launch_id: str | None = None,
    ) -> str:
        if self.is_local:
            return f"[local mode] No logs available for job {job_id}"
        return await self._k8s_get_job_logs(
            job_id, run_id=run_id, namespace=namespace, job_uid=job_uid, launch_id=launch_id
        )

    async def get_cluster_status(self) -> ClusterStatus:
        d = self._local_cluster_status() if self.is_local else await self._k8s_get_cluster_status()
        return _cluster_status_from_dict(d)

    async def get_cluster_metrics(self) -> ClusterMetrics:
        d = self._local_cluster_metrics() if self.is_local else await self._k8s_get_cluster_metrics()
        return _cluster_metrics_from_dict(d)

    async def get_cluster_detail(self) -> ClusterDetail:
        """Cluster name/status/node-count + per-pool detail for the stack view.

        Owns the GKE cluster read that previously lived in
        stack_deployment.get_cluster_status (Phase 9 / Stage 3b). Status fields
        use the uppercase enum-name mapping with an ``UNKNOWN`` default to
        preserve the stack view's existing contract (distinct from the lowercased
        controller_status that get_cluster_status reports).
        """
        if _on_eks():
            return await self._eks_cluster_detail()
        cluster_path = await self._gke_cluster_path()

        gke_client = self._get_gke_client()
        cluster = gke_client.get_cluster(name=cluster_path)

        node_pools = [
            NodePoolStatus(
                name=pool.name,
                machine_type=pool.config.machine_type,
                min_nodes=pool.autoscaling.min_node_count,
                max_nodes=pool.autoscaling.max_node_count,
                # The pool's Ready nodes; initial_node_count is only the pool's seed size.
                current_nodes=await self._ready_nodes(f"{self._NODE_POOL_LABEL}={pool.name}"),
                spot=pool.config.spot,
                status=self._GKE_STATUS_MAP.get(pool.status, "UNKNOWN"),
            )
            for pool in cluster.node_pools
        ]

        return ClusterDetail(
            name=cluster.name,
            status=self._GKE_STATUS_MAP.get(cluster.status, "UNKNOWN"),
            node_count=cluster.current_node_count,
            node_pools=node_pools,
        )

    # -- Cluster lifecycle management (orphan scan / recovery / teardown) ------

    async def list_cluster_names(self, project_id: str, location: str) -> list[str]:
        client = self._get_gke_client()
        response = client.list_clusters(parent=f"projects/{project_id}/locations/{location}")
        return [c.name for c in (response.clusters or [])]

    async def probe_cluster(self, project_id: str, location: str, cluster_name: str) -> ClusterProbe:
        client = self._get_gke_client()
        cluster_path = f"projects/{project_id}/locations/{location}/clusters/{cluster_name}"
        try:
            cluster = client.get_cluster(name=cluster_path)
        except Exception as exc:
            from google.api_core import exceptions as gexc

            if isinstance(exc, gexc.NotFound):
                return ClusterProbe(state="NOT_FOUND")
            # Denied, unavailable, or anything else: the cluster's existence was not checked.
            logger.warning("GKE cluster %s could not be probed (error_type=%s)", cluster_name, type(exc).__name__)
            return ClusterProbe(state="UNVERIFIED")
        endpoint = getattr(cluster, "endpoint", "") or None
        ca_cert = None
        master_auth = getattr(cluster, "master_auth", None)
        if master_auth:
            ca_cert = getattr(master_auth, "cluster_ca_certificate", "") or None
        return ClusterProbe(
            state=self._GKE_STATUS_MAP.get(cluster.status, "UNKNOWN"),
            endpoint=endpoint,
            ca_cert=ca_cert,
            location=getattr(cluster, "location", "") or None,
        )

    async def delete_cluster(self, project_id: str, location: str, cluster_name: str) -> None:
        client = self._get_gke_client()
        client.delete_cluster(name=f"projects/{project_id}/locations/{location}/clusters/{cluster_name}")

    def _cost_estimate_dict(self, job_spec: dict) -> dict:
        # Return the hourly node rate for the pipeline pool so the UI
        # can show $/hr and let the user reason about total cost from
        # the run duration.  Trying to predict total cost is unreliable
        # because actual cost depends on node uptime (autoscaler cooldown),
        # spot preemptions, and shared tenancy.
        status = self._local_cluster_status()
        pool = next(
            (p for p in status.get("node_pools", []) if p["name"] == "bioaf-pipelines"),
            {"machine_type": "n2-standard-4", "spot": False},
        )
        machine_type = pool["machine_type"]
        is_spot = pool.get("spot", False)
        hourly_rate = self._hourly_rate(machine_type, is_spot)

        return {
            "estimated_cost_usd": hourly_rate,
            "currency": "USD",
            "basis": f"{machine_type} {'spot' if is_spot else 'on-demand'} $/hr",
        }

    async def get_cost_estimate(self, job_spec: dict) -> CostEstimate:
        return CostEstimate(**self._cost_estimate_dict(job_spec))

    async def get_job_report(
        self, job_id: str, *, expected: ObjectIdentity | None = None, launch_id: str | None = None
    ) -> str:
        """Read the Nextflow HTML report from the RAW store (exactly ``expected`` when given)."""
        if self.is_local:
            return ""
        if expected is not None:
            exact = await self._read_exact(expected)
            return exact if exact is not None else ""
        return await self._read_gcs_report(job_id, launch_id)

    async def persist_job_logs(
        self,
        job_id: str,
        *,
        run_id: int | None = None,
        namespace: str | None = None,
        job_uid: str | None = None,
        launch_id: str | None = None,
    ) -> bool:
        """Save the head pod's log to the RAW store before the pod is cleaned up."""
        if self.is_local:
            return False
        return await self._k8s_persist_job_logs(
            job_id, run_id=run_id, namespace=namespace, job_uid=job_uid, launch_id=launch_id
        )

    async def get_job_progress(
        self, job_id: str, *, expected: ObjectIdentity | None = None, launch_id: str | None = None
    ) -> JobProgress:
        if self.is_local:
            d = await self._local_get_job_progress(job_id)
        else:
            d = await self._k8s_get_job_progress(job_id, expected=expected, launch_id=launch_id)
        return _job_progress_from_dict(d)

    async def get_connection_command(self, job_id: str) -> str:
        """Unverified legacy form; terminal instructions use ``describe_connection``."""
        from app.adapters.kubernetes.exec_access import PIPELINE_CONTAINER, render_exec_command

        return render_exec_command(
            pod=job_id, namespace=DEFAULT_PIPELINE_NAMESPACE, container=PIPELINE_CONTAINER, context=None, kind="job"
        )

    def connection_setup_guide(self) -> str:
        """The provider-selected guide for the loaded cluster settings, else the neutral fallback."""
        from app.adapters.kubernetes import exec_access
        from app.adapters.kubernetes.connection import KUBECTL_SETUP_GUIDE
        from app.exceptions import ConnectionTargetInvalidError

        try:
            backend = exec_access.backend_for_cluster_auth()
            return exec_access.cluster_access(
                backend, self._cluster_config or {}, DEFAULT_PIPELINE_NAMESPACE
            ).setup_guide
        except ConnectionTargetInvalidError:
            return KUBECTL_SETUP_GUIDE

    async def _acquire(
        self,
        *,
        on=None,
        core: bool = False,
        batch: bool = False,
        rbac: bool = False,
        apps: bool = False,
        api: bool = False,
    ):
        """The one way this adapter gets clients (``GkeConnection.acquire``), all built from one cached client, so an
        operation never mixes clients for two clusters across a refresh.

        ``on``: the handle of the operation these clients serve. They are then acquired on its cluster instance, and
        a connection now on another instance is refused (``ClusterTargetMismatch``). An operation whose handle has no
        verified instance gets no further clients at all (review round 7, finding 1): an unknown target is never a
        wildcard that any later client satisfies.
        """
        from app.adapters.kubernetes.connection import ClusterTargetMismatch

        expected = None
        if on is not None:
            expected = getattr(on, "instance", None)
            if not expected:
                raise ClusterTargetMismatch("the operation's cluster instance is not verified; no client is acquired")
        return await self._gke.acquire(
            expected,
            refresh=False,
            core=self._get_k8s_core_client if core else None,
            batch=self._get_k8s_batch_client if batch else None,
            rbac=self._get_k8s_rbac_client if rbac else None,
            apps=self._get_k8s_apps_client if apps else None,
            api=self._gke.get_api_client if api else None,
        )

    def _connection_clients(self):
        return self._get_k8s_core_client(), self._get_k8s_batch_client()

    def connection_reference(self, target: ConnectionTarget) -> ConnectionTarget:
        if target.namespace:
            return target
        return target.model_copy(update={"namespace": DEFAULT_PIPELINE_NAMESPACE})

    async def describe_connection(self, target: ConnectionTarget) -> ConnectionDescription:
        from app.adapters.kubernetes import exec_access

        if self.is_local:
            raise ConnectionTargetInvalidError(
                "Terminal instructions are not available in simulated compute mode.", reason="simulated_mode"
            )

        backend = exec_access.backend_for_cluster_auth()

        async def load(budget: Callable[[], float]) -> dict:
            await self._ensure_cluster_config_fresh()
            cfg = self._cluster_config if self._cluster_config is not None else {}
            if backend == "gke":
                await exec_access.discover_gke_location(
                    cfg, list_clusters=self._gke_list_clusters, session_factory=self._session_factory, budget=budget
                )
            return cfg

        return await exec_access.resolve_connection(
            target,
            default_namespace=DEFAULT_PIPELINE_NAMESPACE,
            backend=backend,
            load_config=load,
            clients=self._connection_clients,
        )

    # -- Local mode implementations --

    async def _local_submit_job(self, job_spec: dict) -> dict:
        job_id = f"local-{uuid.uuid4().hex[:12]}"
        logger.info("Local mode: submitted job %s", job_id)
        cost_estimate = self._cost_estimate_dict(job_spec)
        return {
            "job_id": job_id,
            "status": "queued",
            "estimated_cost": cost_estimate,
            "namespace": "bioaf-pipelines",
            "node_pool": "bioaf-pipelines",
        }

    async def _local_cancel_job(self, job_id: str) -> dict:
        logger.info("Local mode: cancelled job %s", job_id)
        return {
            "job_id": job_id,
            "status": "cancelled",
            "cancelled_at": datetime.now(timezone.utc).isoformat(),
        }

    async def _local_get_job_status(self, job_id: str) -> dict:
        return {
            "job_id": job_id,
            "status": "completed",
            "started_at": datetime.now(timezone.utc).isoformat(),
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "exit_code": 0,
        }

    async def _local_get_job_progress(self, job_id: str) -> dict:
        return {
            "percent_complete": 100.0,
            "processes": [
                {
                    "name": "LOCAL_PROCESS",
                    "status": "completed",
                    "cpu": 0.0,
                    "memory_gb": 0.0,
                    "duration_s": 0,
                }
            ],
        }

    async def _local_list_jobs(self, filters: dict | None = None) -> list[dict]:
        return []

    def _local_cluster_status(self) -> dict:
        return {
            "controller_status": "running",
            "node_pools": [
                {
                    "name": "bioaf-platform",
                    "machine_type": "e2-standard-2",
                    "min_nodes": 1,
                    "max_nodes": 3,
                    "current_nodes": 1,
                    "status": "healthy",
                },
                {
                    "name": "bioaf-pipelines",
                    "machine_type": "n2-highmem-16",
                    "min_nodes": 0,
                    "max_nodes": 20,
                    "current_nodes": 0,
                    "status": "healthy",
                    "spot": True,
                },
                {
                    "name": "bioaf-interactive",
                    "machine_type": "n2-standard-4",
                    "min_nodes": 0,
                    "max_nodes": 5,
                    "current_nodes": 0,
                    "status": "healthy",
                },
            ],
            "total_nodes": 1,
            "active_nodes": 1,
            "queue_depth": 0,
            "health": "healthy",
        }

    def _local_cluster_metrics(self) -> dict:
        from app.config import settings

        node_rate = settings.local_node_cost_hourly
        return {
            "cpu_utilization_pct": 12.5,
            "memory_utilization_pct": 28.3,
            "cost_burn_rate_hourly": node_rate,
            "node_pools": [
                {
                    "name": "bioaf-platform",
                    "cpu_utilization_pct": 25.0,
                    "memory_utilization_pct": 45.0,
                    "cost_rate_hourly": node_rate,
                },
                {
                    "name": "bioaf-pipelines",
                    "cpu_utilization_pct": 0.0,
                    "memory_utilization_pct": 0.0,
                    "cost_rate_hourly": 0.0,
                },
                {
                    "name": "bioaf-interactive",
                    "cpu_utilization_pct": 0.0,
                    "memory_utilization_pct": 0.0,
                    "cost_rate_hourly": 0.0,
                },
            ],
        }

    # -- K8s client helpers --

    async def _ensure_cluster_config_fresh(self) -> None:
        """Reload cluster config from platform_config when possible.

        Called from async public entry points before they invoke sync K8s
        helpers (which use the sync _get_api_client and don't reload config
        themselves). No-op when _session_factory is missing (test contexts
        where the caller has explicitly seeded _cluster_config) so seeded
        values aren't clobbered.
        """
        if self._session_factory is None:
            return
        await self.load_cluster_config(force=True)

    async def load_cluster_config(self, force: bool = False) -> dict:
        """Read GKE cluster config from platform_config (shared connection)."""
        return await self._gke.load_cluster_config(force=force)

    def _build_out_of_cluster_client(self) -> client.ApiClient:
        return self._gke.build_out_of_cluster_client()

    def _is_token_expired(self) -> bool:
        return self._gke.is_token_expired()

    async def _get_api_client_async(self) -> client.ApiClient:
        return await self._gke.get_api_client_async()

    def _get_api_client(self) -> client.ApiClient:
        return self._gke.get_api_client()

    def _get_k8s_core_client(self):
        """Get a Kubernetes CoreV1Api client. Tests mock this method."""
        return self._gke.core_v1()

    def _get_k8s_batch_client(self):
        """Get a Kubernetes BatchV1Api client. Tests mock this method."""
        return self._gke.batch_v1()

    def _get_k8s_rbac_client(self):
        """Get a Kubernetes RbacAuthorizationV1Api client. Tests mock this method."""
        return self._gke.rbac_v1()

    def _get_k8s_apps_client(self):
        """Get a Kubernetes AppsV1Api client. Tests mock this method."""
        return self._gke.apps_v1()

    async def reconcile_cluster_components(self) -> list[ClusterComponentResult]:
        """Reconcile this cluster's bioAF-managed components from freshly read cluster configuration.

        The deploy and confirmed-update owner (``app.services.cluster_components``) decides what the results mean.
        GKE autoscales natively, so its autoscaler is reported as native. On EKS the autoscaler is reconciled when
        the compute module recorded its role.
        """
        await self._gke.load_cluster_config(force=True)
        cfg = dict(self._cluster_config or {})
        # One bound target for the whole pass: one handle, acquired once when the first component needs it and
        # verified to be the configured cluster, serves both components.
        target = _BoundTarget(self, cfg)
        results = [
            await self._reconcile_autoscaler(cfg, target=target),
            await self._reconcile_workload_log_collector(cfg, target=target),
        ]
        if target.handle is not None and not await self._still_targets(target.handle):
            return [
                ClusterComponentResult(
                    component=r.component,
                    state=ClusterComponentState.FAILED,
                    failure=ClusterComponentFailure.TARGET_CHANGED,
                    desired_revision=r.desired_revision,
                )
                if r.state not in (ClusterComponentState.NOT_CONFIGURED, ClusterComponentState.NATIVE)
                else r
                for r in results
            ]
        return results

    async def _still_targets(self, handle) -> bool:
        """Whether the connection still reaches the cluster the operation's handle was bound to (review round 6,
        finding 1).

        Reacquired on the bound instance (``_acquire(on=...)``), which rebuilds a client cache a settings refresh
        cleared: an empty cache alone is not a change of cluster, only a client of another instance (or none
        buildable) is. A handle without a verified instance never still targets anything (review round 7, finding 1).
        """
        from app.adapters.kubernetes.connection import ClusterTargetMismatch

        bound = getattr(handle, "instance", None)
        if not bound:
            return False
        cached = self._gke.client_instance()
        if cached is not None:
            return cached == bound
        try:
            await self._acquire(on=handle)
        except ClusterTargetMismatch:
            return False
        return True

    async def _reconcile_workload_log_collector(self, cfg: dict, *, target: _BoundTarget) -> ClusterComponentResult:
        """Bring the EKS workload log collector to this release; GKE collects container output natively.

        One cluster handle for every read and write. Every object is read before anything is written: one that
        exists without bioAF's labels (or another collector already reading container logs) stops the pass with no
        change. A current object (its revision annotation) is not written, so a second healthy pass writes nothing.
        Then the rollout is observed on the eligible (pipeline-head) nodes: none yet is complete with delivery
        unobserved; not ready within the deadline is a failure the next infrastructure check retries.
        """
        from app.adapters.compute import log_collector as lc
        from app.platform.aws_installation import installation_id, log_group_name

        component = "workload_log_collector"
        if not _on_eks():
            return ClusterComponentResult(component=component, state=ClusterComponentState.NATIVE)
        role_arn = _configured_value(cfg.get("workload_log_collector_role_arn"))
        account = _configured_value(cfg.get("aws_account_id"))
        region = _configured_value(cfg.get("aws_region"))
        cluster = _configured_value(cfg.get("gke_cluster_name"))
        group = log_group_name(account, region, "workload")
        if not (role_arn and cluster and group and _configured_value(cfg.get("pipeline_runner_role_arn"))):
            return ClusterComponentResult(component=component, state=ClusterComponentState.NOT_CONFIGURED)
        namespace = "bioaf-pipelines"

        def build(authority: str) -> dict:
            return lc.build_log_collector_manifests(
                role_arn=role_arn,
                cluster=cluster,
                region=region,
                installation=installation_id(account, region) or "",
                group=group,
                pipeline_namespace=namespace,
                sa_annotations=self._pod_identity.pod_identity_annotations(role_arn),
                launch_authority=authority,
            )

        desired = None
        try:
            # The pipeline namespace's existing owner creates it (and the runner's identity) when it is missing.
            handle = await target()
            # Launch authority first (review round 2, finding 8): the bound handle must be bioAF's backend, in the
            # launcher group its access entry grants. Otherwise nothing is written and export stays off.
            if lc.LAUNCHER_GROUP not in await asyncio.to_thread(_identity_groups, handle):
                raise _NoLaunchAuthority()
            # The runner identity of the bound configuration, never the provider's current settings.
            await self.ensure_pipeline_namespace(
                namespace, gcp_sa_email=_configured_value(cfg.get("pipeline_runner_role_arn")), handle=handle
            )
            admission = _bound_api(handle, client.AdmissionregistrationV1Api)
            changed, manifests = await asyncio.to_thread(_apply_log_collector, handle, admission, build)
            desired = manifests["daemon_set"]["metadata"]["annotations"][lc.REVISION_ANNOTATION]
            state, eligible, ready = await self._log_collector_rollout(handle, desired)
        except _NoLaunchAuthority:
            failure = ClusterComponentFailure.LAUNCH_AUTHORITY
        except (_CollectorOwnership, ManagedObjectOwnership):
            failure = ClusterComponentFailure.OWNERSHIP
        except ManagedObjectConflict as exc:
            logger.warning("Workload log collector: %s changed or was not kept as written", exc.kind)
            failure = ClusterComponentFailure.TARGET_CHANGED
        except _CollectorOverlap:
            failure = ClusterComponentFailure.OVERLAP
        except ApiException as exc:
            failure = (
                ClusterComponentFailure.DENIED if exc.status in (401, 403) else ClusterComponentFailure.UNAVAILABLE
            )
        except Exception as exc:
            logger.warning("Workload log collector reconcile failed (error_type=%s)", type(exc).__name__)
            failure = ClusterComponentFailure.UNAVAILABLE
        else:
            return ClusterComponentResult(
                component=component,
                state=state,
                failure=ClusterComponentFailure.NOT_READY if state is ClusterComponentState.FAILED else None,
                desired_revision=desired,
                observed_revision=desired if state is not ClusterComponentState.FAILED else None,
                eligible_nodes=eligible,
                ready_nodes=ready,
                changed=changed,
            )
        return ClusterComponentResult(
            component=component, state=ClusterComponentState.FAILED, failure=failure, desired_revision=desired
        )

    async def _log_collector_rollout(self, handle, desired: str) -> tuple[ClusterComponentState, int, int]:
        """The DaemonSet's rollout on eligible nodes, observed until ready or ``LOG_COLLECTOR_ROLLOUT_SECONDS``."""
        from app.adapters.compute import log_collector as lc

        deadline = time.monotonic() + LOG_COLLECTOR_ROLLOUT_SECONDS
        want = ready = 0
        # Readiness counts only within the deadline (review round 5, finding 7): each read is bounded by what remains
        # and a read that answers after it is not accepted; the incomplete state is kept for the next pass.
        while (left := _remaining(deadline)) > 0:
            ds = await k8s_call(
                handle.apps.read_namespaced_daemon_set,
                name=lc.NAME,
                namespace=lc.NAMESPACE,
                _request_timeout=_bounded_timeout(left),
            )
            status = ds.status
            want = int(getattr(status, "desired_number_scheduled", 0) or 0)
            updated = int(getattr(status, "updated_number_scheduled", 0) or 0)
            ready = int(getattr(status, "number_ready", 0) or 0)
            observed = int(getattr(status, "observed_generation", 0) or 0)
            generation = int(getattr(ds.metadata, "generation", 0) or 0)
            current = (ds.metadata.annotations or {}).get(lc.REVISION_ANNOTATION) == desired and observed >= generation
            if _remaining(deadline) <= 0:
                break
            if current and want == 0:
                return ClusterComponentState.AWAITING_NODES, 0, 0
            if current and updated == want and ready == want:
                return ClusterComponentState.CURRENT, want, ready
            await asyncio.sleep(min(LOG_COLLECTOR_POLL_SECONDS, max(0.0, _remaining(deadline))))
        return ClusterComponentState.FAILED, want, ready

    async def _reconcile_autoscaler(self, cfg: dict, *, target: _BoundTarget) -> ClusterComponentResult:
        """The autoscaler pass, from one interpretation of the recorded configuration (deploy, update, launch)."""
        from app.adapters.compute.cluster_autoscaler import AutoscalerVersionUnknown

        component = "cluster_autoscaler"
        if not _on_eks():
            return ClusterComponentResult(component=component, state=ClusterComponentState.NATIVE)
        role_arn = _configured_value(cfg.get("cluster_autoscaler_role_arn"))
        if not role_arn:
            logger.warning("No cluster_autoscaler_role_arn recorded; the Cluster Autoscaler was not installed")
            return ClusterComponentResult(component=component, state=ClusterComponentState.NOT_CONFIGURED)
        try:
            handle = await target()
            writes = await self.ensure_cluster_autoscaler(
                role_arn=role_arn,
                cluster_name=_configured_value(cfg.get("gke_cluster_name")),
                region=_configured_value(cfg.get("aws_region")),
                image=_configured_value(cfg.get("cluster_autoscaler_image")) or None,
                handle=handle,
            )
        except AutoscalerVersionUnknown:
            failure = ClusterComponentFailure.VERSION
        except ClusterComponentOwnership:
            failure = ClusterComponentFailure.OWNERSHIP
        except ManagedObjectConflict:
            failure = ClusterComponentFailure.TARGET_CHANGED
        except ApiException as exc:
            failure = (
                ClusterComponentFailure.DENIED if exc.status in (401, 403) else ClusterComponentFailure.UNAVAILABLE
            )
        except Exception as exc:
            logger.warning("Cluster Autoscaler reconcile failed (error_type=%s)", type(exc).__name__)
            failure = ClusterComponentFailure.UNAVAILABLE
        else:
            return ClusterComponentResult(
                component=component, state=ClusterComponentState.CURRENT, changed=bool(writes)
            )
        return ClusterComponentResult(component=component, state=ClusterComponentState.FAILED, failure=failure)

    async def ensure_cluster_autoscaler(
        self,
        *,
        role_arn: str,
        cluster_name: str,
        region: str,
        image: str | None = None,
        handle,
    ) -> int:
        """Install/refresh the in-cluster Cluster Autoscaler (EKS only).

        EKS managed node groups do not pod-autoscale natively (GKE does), so on
        AWS a launched pipeline/notebook pod that targets a scaled-to-zero pool
        sits Pending forever. This deploys the CA workload (kube-system SA + RBAC
        + Deployment) through the cluster connection -- the same way
        ``ensure_pipeline_namespace`` creates the pipeline namespace/SA -- so it
        is fully code-driven, no manual kubectl. The SA is annotated via the
        PodIdentity seam with the IRSA ``role_arn`` the terraform module created;
        the Deployment's auto-discovery flag matches the ASG tags that module
        stamps. Reconciled through the one owner (``managed_objects``): read
        first, written only where the actual fields drifted, guarded against
        replacement and read back, so a second healthy pass writes nothing.
        Returns how many objects were written. ``handle`` is the pass's one
        verified cluster (``_BoundTarget``); nothing here reloads configuration
        or acquires another client (review round 2, finding 3).

        This is never called on GCP (the deploy flow gates it on cloud_provider);
        it lives on the shared K8s provider only because it needs the cluster
        connection. ``role_arn``/``cluster_name``/``region`` come from
        platform_config (written by the compute deploy).
        """

        if image is None:
            image = await self._autoscaler_image_for_cluster(getattr(handle, "api_client", None))
        sa_annotations = self._pod_identity.pod_identity_annotations(role_arn)
        m = build_cluster_autoscaler_manifests(
            role_arn=role_arn,
            cluster_name=cluster_name,
            region=region,
            sa_annotations=sa_annotations,
            image=image,
        )

        from app.adapters.compute import managed_objects

        core_v1, rbac_v1, apps_v1 = handle.core, handle.rbac, handle.apps
        ns = "kube-system"
        name = "cluster-autoscaler"
        M = managed_objects.ManagedObject
        objects = [
            M(
                "ServiceAccount",
                m["service_account"],
                lambda: core_v1.read_namespaced_service_account(name=name, namespace=ns),
                lambda b: core_v1.create_namespaced_service_account(namespace=ns, body=b),
                lambda b: core_v1.patch_namespaced_service_account(name=name, namespace=ns, body=b),
            ),
            M(
                "ClusterRole",
                m["cluster_role"],
                lambda: rbac_v1.read_cluster_role(name=name),
                lambda b: rbac_v1.create_cluster_role(body=b),
                lambda b: rbac_v1.patch_cluster_role(name=name, body=b),
            ),
            M(
                "ClusterRoleBinding",
                m["cluster_role_binding"],
                lambda: rbac_v1.read_cluster_role_binding(name=name),
                lambda b: rbac_v1.create_cluster_role_binding(body=b),
                lambda b: rbac_v1.patch_cluster_role_binding(name=name, body=b),
            ),
            M(
                "Role",
                m["role"],
                lambda: rbac_v1.read_namespaced_role(name=name, namespace=ns),
                lambda b: rbac_v1.create_namespaced_role(namespace=ns, body=b),
                lambda b: rbac_v1.patch_namespaced_role(name=name, namespace=ns, body=b),
            ),
            M(
                "RoleBinding",
                m["role_binding"],
                lambda: rbac_v1.read_namespaced_role_binding(name=name, namespace=ns),
                lambda b: rbac_v1.create_namespaced_role_binding(namespace=ns, body=b),
                lambda b: rbac_v1.patch_namespaced_role_binding(name=name, namespace=ns, body=b),
            ),
            M(
                "Deployment",
                m["deployment"],
                lambda: apps_v1.read_namespaced_deployment(name=name, namespace=ns),
                lambda b: apps_v1.create_namespaced_deployment(namespace=ns, body=b),
                lambda b: apps_v1.patch_namespaced_deployment(name=name, namespace=ns, body=b),
                restart_for=frozenset({"ServiceAccount"}),  # a repaired identity reaches the running autoscaler
            ),
        ]
        owned = managed_objects.owned_by({"bioaf.io/managed": "true"})
        try:
            writes = await asyncio.to_thread(managed_objects.reconcile_managed, objects, owned=owned)
        except managed_objects.ManagedObjectOwnership as exc:
            raise ClusterComponentOwnership(f"cluster-autoscaler {exc.kind}") from None
        logger.info("Cluster autoscaler ensured for cluster %s (writes=%d)", cluster_name, writes)
        return writes

    async def _autoscaler_image_for_cluster(self, api_client=None) -> str:
        """The CA image pinned for the running cluster's minor.

        Raises AutoscalerVersionUnknown, before anything in the cluster is changed, when the version cannot be read
        or has no pin: a mismatched autoscaler is unsupported, so an existing deployment is kept as it is.
        """
        from app.adapters.compute.cluster_autoscaler import AutoscalerVersionUnknown, autoscaler_image_for

        try:
            info = await asyncio.to_thread(
                lambda: self._get_k8s_version_client(api_client).get_code(_request_timeout=(10, 30))
            )
        except Exception as exc:
            raise AutoscalerVersionUnknown(
                f"Could not read the cluster's Kubernetes version ({type(exc).__name__}), so the Cluster Autoscaler "
                "was left unchanged. Retry when the cluster is reachable, or set cluster_autoscaler_image to the "
                "release matching the cluster's version."
            ) from None
        git_version = getattr(info, "git_version", None)
        image = autoscaler_image_for(git_version)
        if image is None:
            raise AutoscalerVersionUnknown(
                f"No Cluster Autoscaler release is pinned for Kubernetes {git_version}, so it was left unchanged. "
                "Set cluster_autoscaler_image to the release matching the cluster's version."
            )
        return image

    def _get_k8s_version_client(self, api_client=None):
        """A Kubernetes VersionApi client, on the pass's bound client when given. Tests mock this method."""
        # The pass's bound client only (review round 3, finding 1): never the connection's current one.
        return _bound_api(SimpleNamespace(api_client=api_client), client.VersionApi)

    _autoscaler_ready = False
    _autoscaler_ready_for: tuple | None = None
    _autoscaler_repair: asyncio.Lock | None = None

    def _autoscaler_lock(self) -> asyncio.Lock:
        if self._autoscaler_repair is None:
            self._autoscaler_repair = asyncio.Lock()
        return self._autoscaler_repair

    _retained_source_backend: str | None = None
    _retained_source: RetainedLogSource | None = None

    async def _ensure_autoscaler_if_aws(self, launch=None) -> None:
        """Lazily install the Cluster Autoscaler on first pipeline launch (EKS).

        Self-healing entry point: an EKS cluster deployed before this feature (or
        one whose deploy-time install failed) gets the CA the next time a pipeline
        runs, with no teardown/redeploy or manual kubectl. Gated by the presence
        of ``cluster_autoscaler_role_arn`` in cluster config, which only AWS sets
        (GKE autoscales natively), so this is a no-op on GCP. Cached per process
        via ``_autoscaler_ready`` and idempotent regardless. Best-effort: a
        failure must not block the job submit (the pod would just stay Pending, as
        it does today), so it is logged, not raised; a retry happens on the next
        launch since the ready flag is only set on success.
        """
        if not _on_eks():
            return
        cfg = dict((getattr(launch, "config", None) or self._cluster_config) or {})
        # A repair is current for one verified cluster instance and one desired autoscaler (role, image, cluster,
        # region), never for whatever cluster this process talks to next (review round 2, finding 3).
        desired = tuple(
            _configured_value(cfg.get(k))
            for k in ("gke_cluster_name", "aws_region", "cluster_autoscaler_role_arn", "cluster_autoscaler_image")
        )

        def current() -> bool:
            return self._autoscaler_ready and self._autoscaler_ready_for == (self._gke.client_instance(), desired)

        if current():
            return
        async with self._autoscaler_lock():
            # Competing launches repair once; a later one rechecks after the first settled.
            if current():
                return
            # The same bound target as deploy and update: one handle, verified to be this configuration's cluster
            # before anything is written; no configuration reload here.
            # Within a launch, the autoscaler's clients are acquired on the launch's cluster instance.
            given = await self._acquire(on=launch, **_COMPONENT_CLIENTS) if launch is not None else None
            target = _BoundTarget(self, cfg, handle=given)
            result = await self._reconcile_autoscaler(cfg, target=target)
            if target.handle is not None and not await self._still_targets(target.handle):
                result = ClusterComponentResult(
                    component=result.component,
                    state=ClusterComponentState.FAILED,
                    failure=ClusterComponentFailure.TARGET_CHANGED,
                )
            if result.state is ClusterComponentState.CURRENT and target.handle is not None:
                self._autoscaler_ready = True
                self._autoscaler_ready_for = (getattr(target.handle, "instance", None), desired)
        if result.state is ClusterComponentState.FAILED:
            logger.warning(
                "Lazy cluster-autoscaler install failed (failure=%s); pipeline pods may stay Pending",
                result.failure.value if result.failure else "unknown",
            )

    _namespace_ready = False

    async def ensure_pipeline_namespace(
        self, namespace: str = "bioaf-pipelines", gcp_sa_email: str = "", *, handle=None, on=None
    ) -> None:
        """Ensure the pipeline namespace, service account, and role binding exist.

        When gcp_sa_email is provided, the KSA carries the
        iam.gke.io/gcp-service-account annotation so pods get GCP credentials
        via Workload Identity. Without it, Nextflow pods running on the
        bioaf-pipelines node pool (workload_metadata=GKE_METADATA) have no
        GCP identity and GCS reads fail with 'storage.objects.get denied'.
        """
        from kubernetes.client.rest import ApiException

        if handle is None:
            # ``on``: an operation's handle (a launch); the clients are acquired on its cluster instance.
            handle = await self._acquire(on=on, core=True, rbac=True)
        core_v1, rbac_v1 = handle.core, handle.rbac

        # Check if namespace already exists
        try:
            await k8s_call(core_v1.read_namespace, name=namespace)
            logger.info("Namespace %s already exists, skipping setup", namespace)
            if gcp_sa_email:
                await k8s_call(self._patch_sa_annotation, core_v1, namespace, gcp_sa_email)
            self._namespace_ready = True
            return
        except ApiException as e:
            if e.status != 404:
                raise

        # Create namespace
        await k8s_call(
            core_v1.create_namespace,
            body=client.V1Namespace(
                metadata=client.V1ObjectMeta(
                    name=namespace,
                    labels={"bioaf.io/managed": "true"},
                )
            ),
        )
        logger.info("Created namespace %s", namespace)

        # KSA annotations binding the pod to a cloud IAM identity (GKE Workload
        # Identity today); empty when no SA email is configured.
        sa_annotations = self._pod_identity.pod_identity_annotations(gcp_sa_email)

        # Create service account
        await k8s_call(
            core_v1.create_namespaced_service_account,
            namespace=namespace,
            body=client.V1ServiceAccount(
                metadata=client.V1ObjectMeta(
                    name="bioaf-pipeline-runner",
                    labels={"bioaf.io/managed": "true"},
                    annotations=sa_annotations or None,
                )
            ),
        )
        logger.info("Created service account bioaf-pipeline-runner in %s", namespace)

        # Create role binding
        await k8s_call(
            rbac_v1.create_namespaced_role_binding,
            namespace=namespace,
            body=client.V1RoleBinding(
                metadata=client.V1ObjectMeta(
                    name="bioaf-pipeline-runner-binding",
                    labels={"bioaf.io/managed": "true"},
                ),
                role_ref=client.V1RoleRef(
                    api_group="rbac.authorization.k8s.io",
                    kind="ClusterRole",
                    name="edit",
                ),
                subjects=[
                    client.RbacV1Subject(
                        kind="ServiceAccount",
                        name="bioaf-pipeline-runner",
                        namespace=namespace,
                    )
                ],
            ),
        )
        logger.info("Created role binding in %s", namespace)
        self._namespace_ready = True

    def _patch_sa_annotation(self, core_v1, namespace: str, gcp_sa_email: str) -> None:
        """Ensure the bioaf-pipeline-runner KSA carries the pod-identity binding (the upgrade path, where it
        predates pod identity)."""
        ensure_service_account_annotations(
            core_v1,
            namespace=namespace,
            service_account="bioaf-pipeline-runner",
            desired=self._pod_identity.pod_identity_annotations(gcp_sa_email),
        )

    def _pipeline_runner_identity(self, on_eks: bool, cfg=None) -> str:
        """The cloud identity the runner service account is bound to on this cluster.

        EKS: the IRSA role from the deployment outputs, required; there is no other identity a
        pipeline Job may use. GKE: the ``bioaf-pipeline-runner`` Google service account of the
        configured project (empty when none is configured, as before).
        """
        cfg = cfg if cfg is not None else (self._cluster_config or {})
        if on_eks:
            role = cfg.get("pipeline_runner_role_arn") or ""
            if role == "null" or not role:
                raise PipelineRunnerIdentityError(
                    "The pipeline runner role is not configured for this EKS cluster "
                    "(pipeline_runner_role_arn is missing from the deployment outputs), so the Job was not "
                    "submitted. Re-run the compute deployment to restore it."
                )
            return role
        project_id = cfg.get("gcp_project_id", "")
        return f"{PIPELINE_RUNNER_SERVICE_ACCOUNT}@{project_id}.iam.gserviceaccount.com" if project_id else ""

    def _require_runner_binding(self, namespace: str, identity: str, core_v1=None) -> None:
        """Bind the runner service account to ``identity`` and confirm it, or refuse the launch.

        A stale or missing binding is corrected first. If the correction is denied, or the account
        cannot be read, the pod would run as some other identity (or none), so nothing is submitted.
        """
        core_v1 = core_v1 if core_v1 is not None else self._get_k8s_core_client()
        desired = self._pod_identity.pod_identity_annotations(identity)
        try:
            confirm_service_account_annotations(
                core_v1,
                namespace=namespace,
                service_account=PIPELINE_RUNNER_SERVICE_ACCOUNT,
                desired=desired,
                workload="pipeline",
            )
        except ServiceAccountBindingError as exc:
            if exc.reason == "unreadable":
                raise PipelineRunnerIdentityError(
                    f"Could not read the {PIPELINE_RUNNER_SERVICE_ACCOUNT} service account in {namespace} to confirm "
                    "its cloud identity, so the Job was not submitted."
                ) from exc
            raise PipelineRunnerIdentityError(
                f"The {PIPELINE_RUNNER_SERVICE_ACCOUNT} service account in {namespace} is not bound to the configured "
                "pipeline runner role and could not be corrected, so the Job was not submitted. Check that the "
                "backend may patch service accounts in that namespace."
            ) from exc

    # -- K8s API implementations (production) --

    _GKE_STATUS_MAP = {
        0: "STATUS_UNSPECIFIED",
        1: "PROVISIONING",
        2: "RUNNING",
        3: "RECONCILING",
        4: "STOPPING",
        5: "ERROR",
        6: "DEGRADED",
    }

    async def locate_cluster(self, project_id: str, cluster_name: str) -> str:
        """Where ``cluster_name`` is in ``project_id``, from a complete cross-location listing."""
        return await find_gke_cluster_location(project_id, cluster_name, list_clusters=self._gke_list_clusters)

    async def deployed_cluster_location(self) -> str:
        """The deployed GKE cluster's region or zone (recorded, or discovered and recorded)."""
        _project, location, _name = await self._gke_cluster_identity()
        return location

    async def _gke_cluster_path(self) -> str:
        return gke_cluster_path(*await self._gke_cluster_identity())

    async def _gke_cluster_identity(self) -> tuple[str, str, str]:
        """(project, deployed location, cluster name) of the deployed GKE cluster.

        The location is ``gke_cluster_location`` (discovered by cluster name and recorded when an
        older install lacks it), never the installation default ``gcp_region``. Raises
        ``ClusterLocationUnknown`` when the cluster cannot be located; provider errors propagate.
        """
        await self.load_cluster_config()
        cfg = self._cluster_config if self._cluster_config is not None else {}
        cluster_name = _resolve_cfg(cfg, "gke_cluster_name", "GKE_CLUSTER_NAME")
        project_id = _resolve_cfg(cfg, "gcp_project_id", "GCP_PROJECT_ID")
        if not cluster_name or not project_id:
            raise ClusterLocationUnknown(
                "GKE cluster identity not configured (gke_cluster_name / gcp_project_id missing). "
                "Re-run compute deploy to populate platform_config."
            )
        location = await resolve_gke_cluster_location(
            {**cfg, "gke_cluster_name": cluster_name, "gcp_project_id": project_id},
            list_clusters=self._gke_list_clusters,
            session_factory=self._session_factory,
        )
        cfg[LOCATION_KEY] = location
        return project_id, location, cluster_name

    def _gke_list_clusters(self, parent: str, timeout: float = DISCOVERY_TIMEOUT_SECONDS):
        """Blocking GKE list under ``parent`` (``locations/-`` lists every location).

        Returns the whole response: ``missing_zones`` says whether the list is complete. One
        attempt within ``timeout``; no SDK retries past the caller's budget.
        """
        return self._get_gke_client().list_clusters(parent=parent, timeout=timeout, retry=None)

    def _get_gke_client(self):
        """Get a GKE ClusterManager client using platform_config credentials."""
        from google.cloud import container_v1

        cfg = self._cluster_config or {}
        try:
            credentials = _load_gcp_credentials(cfg)
        except Exception:
            return container_v1.ClusterManagerClient()
        return container_v1.ClusterManagerClient(credentials=credentials)

    def _get_gcp_credentials(self):
        """GCP credentials for direct Compute API calls, via credential_injector."""
        return _load_gcp_credentials(self._cluster_config or {})

    def _fetch_regional_quotas(self, project_id: str, region: str) -> dict:
        """Blocking Compute API read of one region's quotas. Called off-loop."""
        from google.cloud import compute_v1

        credentials = self._get_gcp_credentials()
        client = compute_v1.RegionsClient(credentials=credentials)
        region_info = client.get(project=project_id, region=region)

        return {
            quota.metric: QuotaMetric(
                metric=quota.metric,
                usage=float(quota.usage),
                limit=float(quota.limit),
            )
            for quota in (region_info.quotas or [])
        }

    async def get_regional_quotas(
        self, region: str | None = None, pool: str | None = None, *, resolve_pool_disk_type: bool = False
    ) -> dict | None:
        """Read the region's quotas, or None when they cannot be determined.

        This is what the Components page preflight runs on. Moving the pipeline
        pool to pd-balanced at 500 GB was accepted by terraform and by GKE, and
        produced zero schedulable nodes, because pd-balanced bills to
        SSD_TOTAL_GB whose regional limit was 500 GB. Nothing in the product
        could see that; this is the seam that lets it.

        Every failure path returns None rather than raising. The most likely one
        is a service account without `compute.regions.get`, and an install that
        has not granted it must still be able to configure its cluster.
        """
        if _on_eks():
            return await self._aws_regional_quotas(region, pool, resolve_pool_disk_type)
        await self._ensure_cluster_config_fresh()
        cfg = self._cluster_config or {}

        project_id = _resolve_cfg(cfg, "gcp_project_id", "GCP_PROJECT_ID")
        if not project_id:
            return None
        target_region = region or _resolve_cfg(cfg, "gcp_region", "GCP_REGION", default="us-central1")

        try:
            return await asyncio.to_thread(self._fetch_regional_quotas, project_id, target_region)
        except Exception as exc:
            # Debug, not warning: an install without the read permission would
            # otherwise log this on every render of the Components page.
            logger.debug("Regional quota read failed for %s/%s: %s", project_id, target_region, exc)
            return None

    async def _aws_regional_quotas(self, region: str | None, pool: str | None, resolve_disk_type: bool) -> dict | None:
        """The AWS reader (``aws_quota``) for the configured account and region, or None when unknowable.

        Credentials are the step 05 instance-role session with bounded clients. One overall deadline covers
        acquisition and every read; identical requests in flight are coalesced, and at most
        ``concurrent_reads`` reads run per installation. A read that outlives its caller keeps its slot until
        its blocking call exits, so repeated polls cannot pile up threads. No Google credential or API is used.
        """
        from app.adapters.compute import aws_quota
        from app.adapters.credentials.aws import AwsCredentialsProvider

        if self.is_local:
            return None
        budgets = aws_quota.DEFAULT_BUDGETS
        deadline = time.monotonic() + budgets.overall_seconds
        await self._ensure_cluster_config_fresh()
        cfg = dict(self._cluster_config or {})
        if region:
            cfg["aws_region"] = region
        credentials = AwsCredentialsProvider()
        try:
            context = await credentials.acquire(cfg)
        except Exception as exc:
            aws_quota.note_unchecked("every dimension", aws_quota.failure_category(exc))
            return None
        target_region = cfg.get("aws_region") or None

        def work():
            with aws_quota.read_slot(timeout=max(0.0, deadline - time.monotonic())):
                return aws_quota.collect(
                    lambda service: credentials.client(service, target_region, session=context.session),
                    cfg,
                    pool=pool,
                    budgets=budgets,
                    deadline_at=deadline,
                    resolve_disk_type=resolve_disk_type,
                )

        # Only reads for the same recorded deployment identity share one result.
        key = (
            cfg.get("aws_account_id"),
            target_region,
            cfg.get("gke_cluster_name"),
            pool,
            resolve_disk_type,
            aws_quota.identity_fingerprint(cfg),
        )
        try:
            return await aws_quota.reads.run(key, work, timeout=max(0.0, deadline - time.monotonic()))
        except Exception as exc:
            category = "deadline" if isinstance(exc, TimeoutError) else aws_quota.failure_category(exc)
            aws_quota.note_unchecked("every dimension", category, getattr(exc, "operation", None))
            return None

    # GKE stamps every node with the pool it belongs to. This is the label the
    # cluster autoscaler and `kubectl get nodes -l` both key on.
    _NODE_POOL_LABEL = "cloud.google.com/gke-nodepool"
    # EKS stamps managed node-group nodes with their group's name.
    _EKS_NODE_GROUP_LABEL = "eks.amazonaws.com/nodegroup"

    @classmethod
    def _pool_label(cls) -> str:
        """The node label naming a node's pool on this installation's cluster."""
        return cls._EKS_NODE_GROUP_LABEL if _on_eks() else cls._NODE_POOL_LABEL

    def _count_pool_nodes(self, pool_name: str) -> int:
        """Blocking count of the pool's registered nodes (Ready or not). Called off-loop."""
        core_client = self._get_k8s_core_client()
        nodes = core_client.list_node(label_selector=f"{self._pool_label()}={pool_name}")
        return len(nodes.items or [])

    async def count_pool_nodes(self, pool_name: str) -> int | None:
        """How many nodes the pool is currently running, or None if unknown.

        Used to net a pool's own consumption out of the quota headroom it is
        measured against, so re-applying an unchanged config on running nodes is
        not blocked by those nodes.

        This counts live nodes rather than reading ``NodePoolStatus.current_nodes``,
        which is GKE's ``initial_node_count``: on an autoscaling pool that is the
        seed value, not what is running.

        None and 0 are different answers and callers must treat them so. Zero is
        headroom that netting-out will hand back; unknown must not be.
        """
        try:
            return await asyncio.to_thread(self._count_pool_nodes, pool_name)
        except Exception as exc:
            logger.debug("Node count failed for pool %s: %s", pool_name, exc)
            return None

    _RUN_ID_LABEL = "bioaf.io/run-id"
    # Every task pod of a launch with a launch id also carries it, so a task left by an earlier
    # launch that reused the run number is never this launch's evidence (fourth review, finding 5).
    _LAUNCH_ID_LABEL = "bioaf.io/launch-id"

    def _task_selector(self, run_id: int, launch_id: str | None) -> str:
        """The launch's task pods when it has a launch id; a run from before launch ids by run id."""
        selector = f"{self._RUN_ID_LABEL}={run_id}"
        if launch_id:
            selector += f",{self._LAUNCH_ID_LABEL}={launch_id}"
        return selector

    def _read_task_scheduling(self, run_id: int, namespace: str, launch_id: str | None = None) -> dict:
        """Blocking read of a run's task pods and whether they can be placed."""
        from app.adapters.failure_classification import (
            FAILURE_REASON_RESOURCE_EXHAUSTED,
            FAILURE_REASON_UNKNOWN,
            classify_pod_failure,
        )

        core_client = self._get_k8s_core_client()
        pods = core_client.list_namespaced_pod(
            namespace=namespace,
            label_selector=self._task_selector(run_id, launch_id),
        )

        scheduled = 0
        blocked_messages: list[str] = []

        for pod in pods.items or []:
            # A pod with a node assigned has been placed, whatever it does next.
            if getattr(pod.spec, "node_name", None):
                scheduled += 1
                continue
            if getattr(pod.status, "phase", "") != "Pending":
                scheduled += 1
                continue

            # `PodScheduled=False, reason=Unschedulable` is the scheduler saying it
            # cannot place this pod, as opposed to a pod merely starting up.
            for condition in getattr(pod.status, "conditions", None) or []:
                if (
                    condition.type == "PodScheduled"
                    and condition.status == "False"
                    and (condition.reason or "") == "Unschedulable"
                ):
                    blocked_messages.append(condition.message or "")
                    break

        reason = ""
        message = ""
        if blocked_messages:
            # Reuse the enum the notebook and work-node surfaces already report, so
            # one vocabulary covers every "the cloud could not give us a machine".
            joined = " | ".join(m for m in blocked_messages if m)
            reason, message = classify_pod_failure([{"reason": "Unschedulable", "message": joined}])
            # classify_pod_failure returns the literal string "unknown", not an empty one, so a
            # falsy check never fires and run 45 recorded `failure_reason: unknown` for a pod whose
            # cause was plainly stated ("Insufficient ephemeral-storage"). A pod the scheduler could
            # not place has a known cause by definition: the cluster could not supply what it asked
            # for. Naming that beats naming nothing, even when the message matches no known signal.
            if not reason or reason == FAILURE_REASON_UNKNOWN:
                reason = FAILURE_REASON_RESOURCE_EXHAUSTED
            message = message or joined

        return {
            "tasks": len(pods.items or []),
            "scheduled": scheduled,
            "unschedulable": len(blocked_messages),
            "reason": reason,
            "message": message,
        }

    def _read_task_terminations(self, run_id: int, namespace: str, launch_id: str | None = None) -> list[dict]:
        """Blocking read of how this run's task containers died. Called off-loop."""
        core_client = self._get_k8s_core_client()
        pods = core_client.list_namespaced_pod(
            namespace=namespace,
            label_selector=self._task_selector(run_id, launch_id),
        )

        terminations = []
        for pod in pods.items or []:
            for cs in getattr(pod.status, "container_statuses", None) or []:
                terminated = getattr(cs.state, "terminated", None)
                if not terminated:
                    continue
                finished = getattr(terminated, "finished_at", None)
                terminations.append(
                    {
                        "pod": pod.metadata.name,
                        # Private to cleanup (which pod exactly); dropped before the run's public history.
                        "pod_uid": getattr(pod.metadata, "uid", None),
                        "container": cs.name,
                        "exit_code": terminated.exit_code,
                        "reason": terminated.reason or "",
                        "finished_at": finished.isoformat() if finished else None,
                    }
                )
        return terminations

    async def get_task_terminations(
        self, run_id: int, namespace: str = "bioaf-pipelines", *, launch_id: str | None = None
    ) -> list | None:
        """How this run's task containers died, or None if unknowable.

        Exit 137 is SIGKILL, which OOM, disk eviction and Spot preemption all
        produce, and Nextflow only ever sees the number. kubelet knows which it was
        and records it in `containerStatuses[].state.terminated.reason`, but that
        disappears with the pod, and a killed task's own logs can be truncated to
        nothing because Fusion never flushes them.

        Reading it while the pod still exists is what makes the difference between
        diagnosing a failure and inferring one. Three runs were lost to that
        distinction.
        """
        if self.is_local:
            # Simulated compute has no cluster: never build a client (review of 1e1ae20f, finding 1).
            return None
        try:
            return await asyncio.to_thread(
                self._read_task_terminations, run_id, namespace or DEFAULT_PIPELINE_NAMESPACE, launch_id
            )
        except Exception as exc:
            logger.debug("Task termination read failed for run %s: %s", run_id, exc)
            return None

    async def get_task_scheduling(
        self, run_id: int, namespace: str = "bioaf-pipelines", *, launch_id: str | None = None
    ) -> dict | None:
        """Whether this run's task pods can be placed, or None if unknowable.

        None means the cluster could not be asked. It must not be read as "nothing
        is wrong": the caller distinguishes it from a real answer of zero tasks,
        because a monitoring failure must never itself fail a healthy run.
        """
        if self.is_local:
            # Simulated compute has no cluster: never build a client (review of 1e1ae20f, finding 1).
            return None
        try:
            return await asyncio.to_thread(
                self._read_task_scheduling, run_id, namespace or DEFAULT_PIPELINE_NAMESPACE, launch_id
            )
        except Exception as exc:
            logger.debug("Task scheduling read failed for run %s: %s", run_id, exc)
            return None

    def task_cleanup_supported(self) -> bool:
        """Task pods exist only on a real cluster; simulated compute never builds a client."""
        return not self.is_local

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
        """Delete this launch's leftover task pods, bounded; report whether anything can still remain.

        Nextflow creates task pods itself, so deleting the head Job leaves them behind. A pod is
        deleted only when it carries this run's ID and this launch's own ID (re-checked on every
        listed pod), is not a pod of a Job (the head), and still has the UID it was listed with (a
        precondition on the delete). A terminated pod is deleted only when every ended container of
        it is in ``evidence_recorded`` (``"<pod uid>/<container>"``), so its only evidence is never
        removed first, and a replacement under the same name (a new UID) is never covered by an
        older record. ``delete_tasks=False`` deletes nothing (the caller has no evidence this pass)
        but still reports the Job and the pods.

        Work is bounded: at most ``max_deletes`` deletes, nothing started after ``deadline_seconds``
        from the call (reads included). Candidates are tried from ``start_at`` (rotating), so pods that
        keep failing to delete cannot starve the rest.

        CLEAR needs proof that the launch's Job can create no more tasks: the Job is gone, replaced by
        another launch's, or has ended, and none of its pods is still running. An empty pod list alone
        is not that proof. ``job_running`` is None when the Job could not be read.
        """
        from app.adapters.task_cleanup import TaskCleanupOutcome as Outcome
        from app.platform.run_diagnostics_layout import valid_launch_id

        deadline = time.monotonic() + deadline_seconds
        namespace = namespace or DEFAULT_PIPELINE_NAMESPACE
        if self.is_local:
            return TaskCleanupResult(Outcome.UNSUPPORTED, namespace=namespace)
        if not valid_launch_id(launch_id) or not job_id:
            return TaskCleanupResult(Outcome.UNKNOWN, namespace=namespace)
        job_running: bool | None = None
        head_running: bool | None = None
        try:
            await self._ensure_cluster_config_fresh()
            handle = await self._acquire(core=True, batch=True)
            core_client, batch_client = handle.core, handle.batch
            job_running, uid = await self._launch_job(batch_client, namespace, run_id, job_id, job_uid)
            # The Job's state is known from here on, whatever the pod lists do.
            head_running = await self._head_running(core_client, namespace, job_id, uid)
            if time.monotonic() >= deadline:
                return TaskCleanupResult(Outcome.UNKNOWN, job_running=job_running, namespace=namespace)
            pods = await k8s_call(
                core_client.list_namespaced_pod,
                namespace=namespace,
                label_selector=self._task_selector(run_id, launch_id),
            )
        except Exception as exc:
            logger.warning("Task pods of run %s could not be checked (error_type=%s)", run_id, type(exc).__name__)
            return TaskCleanupResult(Outcome.UNKNOWN, job_running=job_running, namespace=namespace)

        found = deleted = failed = kept = 0
        candidates = []
        for pod in pods.items or []:
            meta = pod.metadata
            labels = getattr(meta, "labels", None) or {}
            if labels.get(self._RUN_ID_LABEL) != str(run_id) or labels.get(self._LAUNCH_ID_LABEL) != launch_id:
                continue
            if "job-name" in labels or any(r.kind == "Job" for r in (getattr(meta, "owner_references", None) or [])):
                continue
            found += 1
            if getattr(meta, "deletion_timestamp", None) or not getattr(meta, "uid", None):
                continue
            ended = _ended_containers(pod)
            if ended and not all(f"{meta.uid}/{name}" in evidence_recorded for name in ended):
                kept += 1
                continue
            candidates.append(pod)
        if candidates and delete_tasks:
            offset = start_at % len(candidates)
            candidates = candidates[offset:] + candidates[:offset]
        attempted = 0
        for pod in candidates if delete_tasks else []:
            meta = pod.metadata
            if attempted >= max_deletes or time.monotonic() >= deadline:
                break
            attempted += 1
            try:
                await k8s_call(
                    core_client.delete_namespaced_pod,
                    name=meta.name,
                    namespace=namespace,
                    body=client.V1DeleteOptions(preconditions=client.V1Preconditions(uid=meta.uid)),
                )
                deleted += 1
            except ApiException as exc:
                if exc.status in (404, 409):
                    # Gone already, or the name now belongs to another pod: nothing of this launch's.
                    continue
                failed += 1
                logger.warning("Task pod %s of run %s was not deleted (status=%s)", meta.name, run_id, exc.status)
            except Exception as exc:
                failed += 1
                logger.warning(
                    "Task pod %s of run %s was not deleted (error_type=%s)", meta.name, run_id, type(exc).__name__
                )
        clear = found == 0 and job_running is False and head_running is False
        return TaskCleanupResult(
            Outcome.CLEAR if clear else Outcome.PENDING,
            found=found,
            deleted=deleted,
            failed=failed,
            kept_for_evidence=kept,
            job_running=job_running,
            namespace=namespace,
        )

    async def _launch_job(
        self, batch_client, namespace: str, run_id: int, job_id: str, job_uid: str | None
    ) -> tuple[bool, str | None]:
        """(this launch's Job exists and has not ended, the UID its pods are owned by).

        A Job under the name that is another run's, or another launch's (a different UID), is not
        this launch's: this launch's Job is gone. Without a recorded UID, a Job carrying the run's
        label counts as this launch's. Read failures raise.
        """
        try:
            job = await k8s_call(batch_client.read_namespaced_job, name=job_id, namespace=namespace)
        except ApiException as exc:
            if exc.status != 404:
                raise
            return False, job_uid
        labels = getattr(job.metadata, "labels", None) or {}
        live_uid = getattr(job.metadata, "uid", None)
        if labels.get(PIPELINE_RUN_LABEL) != str(run_id) or (job_uid and live_uid != job_uid):
            return False, job_uid
        ended = any(
            c.type in ("Complete", "Failed") and c.status == "True"
            for c in (getattr(job.status, "conditions", None) or [])
        )
        return (not ended and not getattr(job.metadata, "deletion_timestamp", None)), live_uid

    async def _head_running(self, core_client, namespace: str, job_id: str, uid: str | None) -> bool:
        """Whether a pod of the launch's Job is still running. Without a UID, any unfinished pod of
        the Job name counts (unsure is running: it only delays the end of cleanup). Read failures raise."""
        pods = await k8s_call(core_client.list_namespaced_pod, namespace=namespace, label_selector=f"job-name={job_id}")
        for pod in pods.items or []:
            meta = pod.metadata
            if uid:
                owners = getattr(meta, "owner_references", None) or []
                pod_labels = getattr(meta, "labels", None) or {}
                owned = any(r.kind == "Job" and r.uid == uid for r in owners) or uid in (
                    pod_labels.get("controller-uid"),
                    pod_labels.get("batch.kubernetes.io/controller-uid"),
                )
                if not owned:
                    continue
            if getattr(pod.status, "phase", None) not in ("Succeeded", "Failed"):
                return True
        return False

    async def launch_job_running(
        self, run_id: int, *, namespace: str | None, job_id: str, job_uid: str | None
    ) -> bool | None:
        """Whether this launch's Job exists and has not ended; None when it cannot be read.

        Reads only the Job, so a failed pod listing never hides a Job that still has to be stopped.
        """
        if self.is_local or not job_id:
            return None
        try:
            await self._ensure_cluster_config_fresh()
            handle = await self._acquire(core=True, batch=True)
            batch_client = handle.batch
            namespace = namespace or DEFAULT_PIPELINE_NAMESPACE
            running, uid = await self._launch_job(batch_client, namespace, run_id, job_id, job_uid)
            if not running and uid:
                # The Job is gone or ended, but a pod of it (an orphaned head) may still be running.
                core_client = handle.core
                running = await self._head_running(core_client, namespace, job_id, uid)
            return running
        except Exception as exc:
            logger.warning("The Job of run %s could not be read (error_type=%s)", run_id, type(exc).__name__)
            return None

    NEXTFLOW_IMAGE = "nextflow/nextflow:25.10.4"

    @staticmethod
    def _build_nextflow_command(
        job_spec: NextflowJobSpec | dict,
        report_gcs_path: str = "",
        trace_gcs_path: str = "",
        igenomes_ignore: bool = False,
        outdir: str | None = None,
    ) -> list[str]:
        """Build a Nextflow run command from the job spec.

        Translates pipeline_source, pipeline_version, parameters, and
        sample_sheet into the head pod's ``/bin/sh -c`` command. The shell is
        there only for the fixed ``cat /data/nextflow.config &&`` prologue; every
        argument after it is quoted with ``shlex.join``, so no value can run a
        command, and each parameter is one ``--key=value`` argument, so no value
        can become another flag (see ``app.platform.nextflow_params``).

        ``outdir`` is the run's authorized output location and is emitted once,
        last. A parameter named ``outdir`` is accepted only when it names that
        same location; ``input`` is always the platform's samplesheet. Names are
        checked here as well as at launch, because typed, legacy and replayed
        specs reach this without passing the launch.

        When ``igenomes_ignore`` is set (AWS runs), append ``--igenomes_ignore
        true`` unless the run already sets it. nf-core pipelines default
        ``igenomes_base`` to ``s3://ngi-igenomes/igenomes/`` (a public AWS bucket),
        and schema validation reads that path. On AWS the pipeline pod's IRSA
        creds are scoped to ``bioaf-*``, so the SIGNED read of ngi-igenomes 403s;
        on GCP the same read goes out anonymous and succeeds. Defaulting igenomes
        off on AWS avoids the 403 for pipelines that do not need iGenomes (bioAF
        manages references via its own bucket). GCP passes ``False`` -> unchanged.
        """
        spec = job_spec if isinstance(job_spec, NextflowJobSpec) else job_spec_from_dict(job_spec)
        if not isinstance(spec, NextflowJobSpec):
            raise ValueError("A Nextflow command needs a pipeline_source")
        pipeline_source = spec.pipeline_source
        pipeline_version = spec.pipeline_version
        parameters = spec.parameters
        sample_sheet = spec.sample_sheet

        for name, value in (("pipeline source", pipeline_source), ("pipeline version", pipeline_version)):
            if value and str(value).startswith("-"):
                raise ValidationError(f"The {name} {value!r} would be read as a Nextflow option")
        refuse_malformed_parameter_names(parameters)
        if "input" in parameters:
            raise ValidationError("The input parameter is the platform's samplesheet and cannot be supplied")
        stated_outdir = parameters.get("outdir")
        if outdir is None:
            outdir = str(stated_outdir) if stated_outdir is not None else None
        elif stated_outdir is not None and directory_prefix(str(stated_outdir)) != directory_prefix(outdir):
            raise ValidationError("A run's outdir is its authorized output location and cannot be redirected")

        args = ["nextflow", "run", pipeline_source]

        if pipeline_version:
            args.extend(["-r", pipeline_version])

        # Use a generated nextflow.config with K8s executor settings.
        # GKE uses containerd (no Docker daemon), so -profile docker won't work.
        args.extend(["-c", "/data/nextflow.config"])

        if sample_sheet:
            args.extend(["--input", "/data/samplesheet.csv"])

        # Write Nextflow HTML report to GCS so it persists after pod cleanup
        if report_gcs_path:
            args.extend(["-with-report", report_gcs_path])

        # Write Nextflow execution trace to GCS
        if trace_gcs_path:
            args.extend(["-with-trace", trace_gcs_path])

        # Default iGenomes off on AWS (signed IRSA reads 403 on the public
        # ngi-igenomes bucket). Skip when the run sets igenomes_ignore explicitly
        # so an operator override below still wins.
        if igenomes_ignore and "igenomes_ignore" not in parameters:
            args.append(parameter_argument("igenomes_ignore", "true"))

        for key, value in sorted(parameters.items()):
            if key in INTERNAL_PARAMS or key == "outdir":
                continue
            args.append(parameter_argument(key, value))

        if outdir is not None:
            args.append(parameter_argument("outdir", outdir))

        # Log the config file before running so it appears in pod logs
        return ["/bin/sh", "-c", "cat /data/nextflow.config && " + shlex.join(args)]

    @staticmethod
    def _durable_outdir(experiment_id: int | None, run_id: int, *, cfg, storage) -> str:
        """The run's authorized output location in the results bucket of ``cfg`` (the launch's own configuration),
        as ``storage`` (the launch's one storage adapter) names it (review round 4, finding 5).

        The same location the monitor and the registration CLI collect from (see
        ``app.platform.run_output_layout``). FAILS CLOSED when no results bucket
        can be resolved, rather than letting outdir fall back to a pod-local path
        that the Job's ttlSecondsAfterFinished destroys an hour later (the (!)E
        silent-loss path).
        """
        results_bucket = _resolve_results_bucket(cfg or {})
        if not results_bucket:
            raise RuntimeError(
                "Cannot launch pipeline: no results bucket is configured (set "
                "results_bucket_name in platform_config, or a bioaf-raw- prefixed "
                "raw_bucket_name). Refusing to write outputs to a pod-local path "
                "that is destroyed at pod cleanup."
            )
        try:
            key = run_output_key(run_id=run_id, experiment_id=experiment_id)
        except ValueError as e:
            raise RuntimeError(f"Cannot launch pipeline: {e}") from e
        # Backend-neutral outdir URI (gs:// on GCS, s3:// on S3) via the storage
        # seam, instead of a hardcoded gs:// literal.
        return storage.build_uri(results_bucket, key)

    @staticmethod
    def scratch_work_dir_key(run_id: int) -> str:
        """Where this run's Nextflow work dir lives under the raw bucket.

        Delegates to the shared layout so the launcher and the reaper can never drift:
        if they did, the reaper would delete nothing, which looks identical to having
        nothing to delete.
        """
        return work_dir_key(run_id)

    # RAM the genome index and STAR's own structures need alongside the BAM sort
    # buffer. A human GRCh38 index is ~30 GB resident for the whole step; the rest is
    # STAR's working set and headroom before the kernel intervenes.
    _GENOME_INDEX_RESERVE_GB = 45

    _STEP_DISK_REQUEST_GB = 120

    # Measured GKE allocatable capacity (app.platform.node_capacity), for specs without a resolved pool.
    _MACHINE_ALLOCATABLE = GKE_MACHINE_ALLOCATABLE

    @staticmethod
    def _build_nextflow_k8s_config(
        namespace: str,
        has_gcs_secret: bool,
        gcs_work_dir: str | None = None,
        pipeline_machine_type: str | None = None,
        ignore_igenomes_base: bool = False,
        pipeline_disk_gb: int | None = None,
        run_id: int | None = None,
        pipeline_pool: PipelinePoolCapacity | None = None,
        launch_id: str | None = None,
        storage=None,
    ) -> str:
        """Build a nextflow.config for K8s executor mode.

        ``storage`` (required with ``gcs_work_dir``) is the launch's one storage adapter, which supplies the work
        directory's directives (review round 4, finding 5).

        Each Nextflow process runs as its own K8s pod. The config ensures
        pods use the right service account, have GCS credentials when
        available, and share a GCS-backed work directory so the head pod
        and process pods can exchange command scripts and data.

        When ``ignore_igenomes_base`` is set (AWS runs), tell nf-schema to skip
        validating the ``igenomes_base`` parameter. nf-core defaults it to the
        public ``s3://ngi-igenomes/igenomes/`` bucket and nf-schema's
        ``directory-path`` format check does a live S3 access to validate it; on
        AWS the pipeline pod's IRSA creds (scoped to ``bioaf-*``) sign that read
        and get 403, so validation fails before the pipeline starts. (On GCP the
        same read is anonymous and succeeds, so GCP omits this.) ``ignoreParams``
        is the nf-schema 2.x user list and merges with the pipeline's
        ``defaultIgnoreParams``, so it does not clobber the pipeline's own.
        """
        lines = [
            "process.executor = 'k8s'",
            f"k8s.namespace = '{namespace}'",
            "k8s.serviceAccount = 'bioaf-pipeline-runner'",
        ]

        # Stamp every task pod with the run that created it. Nextflow sets no bioAF
        # labels of its own and several runs share this namespace, so without it a
        # Pending pod cannot be attributed and `_k8s_get_job_status` sees only the
        # HEAD pod (it selects on `job-name`). That is why run 44 reported `running`
        # for 35 minutes while eleven tasks sat unschedulable.
        if run_id is not None and launch_id:
            lines.append(
                f"process.pod = [[label: 'bioaf.io/run-id', value: '{run_id}'], "
                f"[label: 'bioaf.io/launch-id', value: '{launch_id}']]"
            )
        elif run_id is not None:
            lines.append(f"process.pod = [[label: 'bioaf.io/run-id', value: '{run_id}']]")

        # Skip nf-schema's live S3 validation of the public igenomes_base default
        # (IRSA-signed reads 403 on ngi-igenomes). AWS-gated; GCP never sets this.
        if ignore_igenomes_base:
            lines.append("validation.ignoreParams = ['igenomes_base']")

        # Scratch workDir so head and process pods share files. The storage
        # backend supplies its Nextflow workDir directives (ScratchWorkDir seam):
        # GCS overlays the gs:// workDir with Wave+Fusion as a local filesystem.
        if gcs_work_dir:
            if storage is None:
                raise ValueError("a Nextflow work directory needs the launch's storage adapter")
            lines.extend(storage.nextflow_scratch_directives(gcs_work_dir))

        # Resource limits and preemption-aware retry strategy (ADR-042).
        # Prevents retry escalation from requesting more than a single
        # node can provide, and retries Spot preemptions without
        # escalating resources.
        # The pool's capacity comes resolved from the service for this provider; without it (a legacy
        # dict spec) the GKE table sizes the cluster's machine name, as it always has.
        if pipeline_pool is not None:
            cpus, mem_gb = pipeline_pool.cpus, pipeline_pool.memory_gb
        else:
            machine = pipeline_machine_type or "n2-highmem-16"
            cpus, mem_gb = KubernetesComputeProvider._MACHINE_ALLOCATABLE.get(machine, GKE_ALLOCATABLE_FALLBACK)
        # An unresolvable machine gets no ceiling at all: another machine's would be wrong.
        if cpus is not None and mem_gb is not None:
            lines.append(f"process.resourceLimits = [cpus: {cpus}, memory: '{mem_gb}.GB']")

        # Ephemeral storage, which nothing declared until run 43 was evicted for want of it:
        # "The node was low on resource: ephemeral-storage ... Container was using 80520660Ki,
        # request is 0". Nextflow's `disk` directive is what the k8s executor turns into an
        # ephemeral-storage request, and with no request the scheduler packs two genome-scale steps
        # onto one node and kubelet kills the larger of them, hours in.
        #
        # The request is CONSTANT across attempts. A retry processes the same data and has the same
        # footprint, so it needs the same room. An earlier version multiplied it by `task.attempt`
        # on the theory that an evicted task should come back asking for more; nothing about the
        # workload justifies that, and it is what killed run 45. Attempt 2 asked for 480Gi against
        # 339 GiB of allocatable, so every retry was unschedulable forever while the run hung.
        #
        # Sized against what a node can ALLOCATE, not its raw disk. A 500 GB GKE node reports
        # 488 GiB of capacity and only 339 GiB allocatable: the OS, container images and kubelet's
        # eviction threshold take roughly 30%, not the flat 20 GB the previous formula assumed. A
        # request above allocatable schedules nowhere at all.
        if pipeline_pool is not None:
            allocatable_gb = pipeline_pool.disk_allocatable_gb
        else:
            raw_disk_gb = pipeline_disk_gb or 100
            allocatable_gb = gke_disk_allocatable_gb(raw_disk_gb)
        disk_request_gb = max(10, min(KubernetesComputeProvider._STEP_DISK_REQUEST_GB, allocatable_gb))
        lines.append(f'process.disk = {{ "{disk_request_gb}.GB" }}')

        lines.append("process.maxRetries = 3")
        # Exit 143 (SIGTERM) and 137 (SIGKILL) from Spot preemption: retry
        # without escalating. Other failures: escalate then finish.
        lines.append(
            "process.errorStrategy = { "
            "task.exitStatus in [143, 137, 247] "
            "? (task.attempt <= 3 ? 'retry' : 'finish') "
            ": (task.attempt <= 2 ? 'retry' : 'finish') }"
        )

        # Build k8s.pod directives for task pod placement, secrets, and env.
        #
        # Placement: the bioaf-pipelines pool is tainted (bioaf.io/pool=pipelines:NoSchedule) so
        # GKE-managed system addons can never pin an expensive node and block scale-to-zero. Task
        # pods therefore MUST carry the matching toleration to schedule there, plus a nodeSelector
        # pinning them to the pool. Nextflow 25.10 supports the `toleration` pod option (an earlier
        # assumption that it did not is why the pool used to be left untainted).
        #
        # safe-to-evict=false keeps long-running steps (STAR_GENOMEGENERATE, alignment, ...) from
        # being killed when the autoscaler decides their node is "underutilized".
        pod_directives: list[str] = [
            "[annotation: 'cluster-autoscaler.kubernetes.io/safe-to-evict', value: 'false']",
            "[nodeSelector: 'bioaf.io/pool=pipelines']",
            "[toleration: [key: 'bioaf.io/pool', operator: 'Equal', value: 'pipelines', effect: 'NoSchedule']]",
        ]
        if has_gcs_secret:
            pod_directives.append("[secret: 'bioaf-gcs-sa-key', mountPath: '/secrets/gcp']")
            pod_directives.append("[env: 'GOOGLE_APPLICATION_CREDENTIALS', value: '/secrets/gcp/key.json']")

        lines.append("k8s.pod = [" + ", ".join(pod_directives) + "]")

        # Docker is the default container engine for nf-core
        lines.append("docker.enabled = true")

        # MultiQC 1.20+ no longer writes multiqc_plots/png/ by default. The
        # bioAF QC dashboard collects PNGs from that directory, so force
        # MultiQC to export them by passing --export. Scope this to the MULTIQC
        # process selector so only the MultiQC task picks it up.
        #
        # ext.args is set to a plain value, NOT a closure that reads
        # task.ext.args. A closure like `{ (task.ext.args ?: '') + ' --export' }`
        # is self-referential: at resolution time task.ext.args is this very
        # closure, so it recurses forever and Nextflow aborts MULTIQC with
        # java.lang.StackOverflowError before the process runs. Nextflow has no
        # native append for ext.args (a later assignment fully replaces the
        # earlier one), so we override outright. This drops nf-core's default
        # MULTIQC ext.args (the --title from params.multiqc_title); the QC
        # dashboard does not depend on the report title.
        lines.append("process { withName: 'MULTIQC' { ext.args = '--export' } }")

        # Cap STAR's BAM sort buffer well below the pod's memory limit.
        #
        # nf-core derives `--limitBAMsortRAM` from `task.memory`, so STAR was handed
        # 118111600640 bytes on run 46: exactly 110 GiB, the pod's ENTIRE allowance. It
        # also holds the genome index resident for the whole step, so the sum could
        # never fit and the kernel killed it 103 times in 9 hours, roughly one every
        # five minutes. (Spot preemption yields the same exit 137 but nothing like that
        # rate; the frequency is what identifies this as a deterministic crash.)
        #
        # Sized as memory minus the index reserve, and never more than half the pod. A
        # plain fraction breaks down on smaller machines, where the index is a large
        # share of total RAM: half of 55 GiB is 27, and 27 plus a 30 GB index still does
        # not fit. Whatever STAR cannot hold in the buffer it spills to disk, which is
        # slower but survivable, and what the 120 GB ephemeral request is there for.
        # `ext.args` REPLACES the pipeline's value rather than appending, and
        # nf-core/scrnaseq puts every STAR flag in that one string. Setting only the
        # sort limit would drop `--readFilesCommand zcat` (the reads are gzipped) and
        # `--outSAMtype BAM SortedByCoordinate` (no BAM for anything downstream), so
        # the upstream flags are carried here verbatim. They mirror
        # conf/modules.config in nf-core/scrnaseq 4.1.0 and should be re-checked when
        # the pipeline version moves.
        # Sized from the node's memory, so it is left to the pipeline when that is unknown.
        if mem_gb is not None:
            sort_ram_gb = max(4, min(mem_gb // 2, mem_gb - KubernetesComputeProvider._GENOME_INDEX_RESERVE_GB))
            sort_ram_bytes = sort_ram_gb * 1024**3
            star_args = (
                "--readFilesCommand zcat --runDirPerm All_RWX --outWigType bedGraph "
                "--twopassMode Basic --outSAMtype BAM SortedByCoordinate "
                f"--limitBAMsortRAM {sort_ram_bytes}"
            )
            lines.append(f"process {{ withName: 'STAR_ALIGN' {{ ext.args = '{star_args}' }} }}")

        return "\n".join(lines)

    async def _read_gcp_credentials(self, handle) -> tuple[str, str]:
        """The launch's GCP credential source and key, for its verified cluster only (review round 5, finding 1).

        The key-staging owner (``key_secret.staging_config``) re-reads the stored settings for ``handle``'s cluster
        instance (``GkeConnection.current_config``), so a key saved or rotated for that cluster takes effect at once,
        and settings that now name another cluster (or no verifiable one) are refused with ``ClusterTargetMismatch``
        before anything is staged or submitted. A cluster backend that never uses the key reads none.
        """
        from app.adapters.kubernetes.key_secret import staging_config

        cfg = await staging_config(self._gke, handle, uses_key=self._gke.uses_credential("gcp_service_account_key"))
        if cfg is None:
            return "vm_default", ""
        return cfg.get("gcp_credential_source") or "vm_default", cfg.get("gcp_service_account_key") or ""

    def _ensure_gcs_secret(self, namespace: str, credential_source: str, sa_key: str, core_client) -> bool:
        """Create a K8s Secret with the GCP SA key for GCS access.

        Only mounts a key file when ``credential_source == "service_account_key"``
        -- in ``vm_default`` mode, gsutil falls back to ADC on the node.

        Returns True if the secret exists (created or already present).
        """
        import base64

        from kubernetes.client.rest import ApiException

        if credential_source != "service_account_key" or not sa_key:
            return False

        # ``core_client``: the launch's, acquired on its verified cluster (review round 3, finding 2).
        secret_name = "bioaf-gcs-sa-key"

        try:
            core_client.read_namespaced_secret(name=secret_name, namespace=namespace)
            return True
        except ApiException as e:
            if e.status != 404:
                logger.warning("Error checking GCS secret: %s", e)
                return False

        core_client.create_namespaced_secret(
            namespace=namespace,
            body={
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": secret_name, "labels": {"bioaf.io/managed": "true"}},
                "type": "Opaque",
                "data": {"key.json": base64.b64encode(sa_key.encode()).decode()},
            },
        )
        logger.info("Created GCS SA key secret in %s", namespace)
        return True

    def _ensure_ssh_key_secret(self, namespace: str, run_id: int | str, ssh_private_key: str, core_client) -> str:
        """Create a per-run K8s Secret with an SSH private key for git clone access.

        Returns the K8s resource name so callers can mount it.
        """
        import base64

        from kubernetes.client.rest import ApiException

        # ``core_client``: the launch's, acquired on its verified cluster (review round 3, finding 2).
        resource_name = f"bioaf-ssh-key-{run_id}"

        try:
            core_client.read_namespaced_secret(name=resource_name, namespace=namespace)
            return resource_name
        except ApiException as exc:
            if exc.status != 404:
                logger.exception("Error checking SSH resource")
                raise

        core_client.create_namespaced_secret(
            namespace=namespace,
            body={
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": resource_name, "labels": {"bioaf.io/managed": "true"}},
                "type": "Opaque",
                "data": {"id_rsa": base64.b64encode(ssh_private_key.encode()).decode()},
            },
        )
        logger.info("Created SSH resource in namespace %s for run %s", namespace, run_id)
        return resource_name

    async def _k8s_submit_job(self, job_spec: JobSpec | dict) -> dict:
        """Submit a real Kubernetes Job to the cluster.

        The effects live here: cluster config, namespace and autoscaler setup, credential reads,
        Secret creation, and the submission. So do the values that need the clock, the cluster
        config or the storage backend. The manifest itself comes from the pure
        ``build_job_manifest``. A legacy dict spec is read into the typed form first.
        """
        spec = (
            job_spec if isinstance(job_spec, (NextflowJobSpec, CustomCommandJobSpec)) else job_spec_from_dict(job_spec)
        )

        # Force-reload cluster config. The sync _get_api_client() used by
        # downstream sync K8s helpers does not itself reload config, so
        # without this call a backend that started before compute deploy
        # will fail with "No GKE cluster endpoint in platform_config"
        # even after deploy finishes.
        await self._ensure_cluster_config_fresh()

        namespace = spec.namespace

        # Ensure namespace, service account, and role binding exist on first use.
        # Pass the pipeline-runner cloud identity so the KSA gets the right
        # pod-identity annotation (the PodIdentity seam maps it): on GCP the
        # bioaf-pipeline-runner GSA email -> iam.gke.io/gcp-service-account; on AWS
        # the IRSA role ARN -> eks.amazonaws.com/role-arn.
        #
        # The resolved cluster backend selects the credential path. A leftover setting from another
        # cloud (a project ID on EKS, a role ARN on GKE) never does.
        on_eks = _on_eks()
        # One verified cluster for the whole launch (review round 2, finding 3 and 8): the runner identity, the
        # namespace, the autoscaler repair, the launch authority and the Job itself all use this handle and its own
        # configuration, never clients or settings resolved again after a refresh.
        handle = await self._acquire(batch=True, api=on_eks)
        if not getattr(handle, "instance", None):
            # Positive identity before any launch effect (review round 7, finding 1): the namespace, the runner
            # binding, the autoscaler repair, credentials, Secrets and the Job all need a verified cluster instance
            # (an endpoint and CA the connection recognizes), as managed writes do.
            raise PipelineRunnerIdentityError(
                "The pipeline cluster could not be identified (its endpoint and CA are not recorded), so nothing was "
                "prepared or submitted. Check the compute deployment, then retry."
            )
        cfg = dict(getattr(handle, "config", None) or self._cluster_config or {})
        runner_role_arn = cfg.get("pipeline_runner_role_arn", "")
        pipeline_runner_identity = self._pipeline_runner_identity(on_eks, cfg)
        if not self._namespace_ready:
            await self.ensure_pipeline_namespace(namespace, gcp_sa_email=pipeline_runner_identity, on=handle)
        if on_eks:
            # Checked on every launch, cached namespace or not: the binding the pod gets is the one
            # on the service account when the Job is created.
            runner = await self._acquire(on=handle, core=True)
            await k8s_call(self._require_runner_binding, namespace, pipeline_runner_identity, runner.core)

        # On EKS, make sure the Cluster Autoscaler is running before the head pod
        # goes Pending -- otherwise its scale-to-zero pool never gets a node and
        # the run hangs with empty logs. No-op on GCP (native autoscaling).
        await self._ensure_autoscaler_if_aws(launch=handle)

        if on_eks:
            # EKS pods authenticate through IRSA. No Google key is read, created or mounted, even
            # when stale Google settings or an old Secret remain; an old Secret is left untouched.
            has_gcs_secret = False
        else:
            # Ensure GCS credentials secret exists for bucket access. Read the
            # SA key fresh from platform_config so a key saved or rotated through
            # the Settings UI takes effect without a backend restart.
            credential_source, sa_key = await self._read_gcp_credentials(handle)
            has_gcs_secret = False
            if credential_source == "service_account_key" and sa_key:
                # Refused when the connection left the launch's cluster (review round 3, finding 2).
                staging = await self._acquire(on=handle, core=True)
                has_gcs_secret = await k8s_call(
                    self._ensure_gcs_secret, namespace, credential_source, sa_key, staging.core
                )

        # Nextflow's iGenomes policy is unchanged: it still follows the configured runner role.
        on_aws = bool(runner_role_arn and runner_role_arn != "null")

        # job_name embeds an epoch-second suffix so the K8s Job name and the
        # derived GCS paths (-with-report, -with-trace, persisted log) are
        # unique even when run_id is recycled (e.g., after a DB sequence
        # reset). Reads use pipeline_runs.k8s_job_name as the authoritative
        # key, so the suffix flows through transparently.
        job_name = f"bioaf-pipeline-{spec.run_id}-{int(time.time())}"

        from app.adapters.registry import get_storage_adapter

        # One storage adapter for every destination and image this launch names (review round 4, finding 5), looked
        # up once, and only by a launch that names any.
        builds = isinstance(spec, NextflowJobSpec) and builds_nextflow(spec)
        stages = isinstance(spec, CustomCommandJobSpec) and bool(spec.stage_commands)
        storage = get_storage_adapter() if builds or stages else None

        # This launch's own id (``uuid4().hex``, as environment build attempts use). The launch's
        # report, trace and saved log are keyed by it, so no other launch can ever share them, not
        # even one that reuses a run number and launch second (owner decision, 2026-12-14).
        launch_id = uuid.uuid4().hex

        nextflow: NextflowLaunch | None = None
        if builds and isinstance(spec, NextflowJobSpec):
            nextflow = self._resolve_nextflow_launch(
                spec, job_name, has_gcs_secret, on_aws, storage, cfg=cfg, launch_id=launch_id
            )

        # Custom pipeline: SSH key secret for its init steps (e.g., git clone).
        # Created before the Job; a Job the API then rejects leaves it behind.
        if isinstance(spec, CustomCommandJobSpec) and spec.ssh_private_key:
            staging = await self._acquire(on=handle, core=True)  # refused when the connection left the launch's cluster
            await k8s_call(self._ensure_ssh_key_secret, namespace, spec.run_id, spec.ssh_private_key, staging.core)

        # The stage container runs the storage backend's CLI image (CopyStager seam);
        # GCS -> google/cloud-sdk:slim.
        staging_image = storage.staging_image() if stages and storage is not None else ""
        job_manifest = build_job_manifest(
            spec,
            ManifestInputs(
                job_name=job_name,
                has_gcs_secret=has_gcs_secret,
                staging_image=staging_image,
                nextflow=nextflow,
                launch_authority=await self._launch_authority(handle),
            ),
        )

        if not await self._still_targets(handle):
            # The connection moved to another cluster after this launch read its evidence: nothing is written. A
            # refresh that only cleared the client cache is rebuilt on the launch's instance, not refused.
            raise PipelineRunnerIdentityError(
                "The cluster connection changed while the Job was being prepared, so it was not submitted. Retry."
            )
        created = await k8s_call(handle.batch.create_namespaced_job, namespace=namespace, body=job_manifest)

        cost_estimate = self._cost_estimate_dict(spec)

        result = {
            "job_id": job_name,
            "namespace": namespace,
            "status": "queued",
            "estimated_cost": cost_estimate,
            "launch_id": launch_id,
        }
        # The UID Kubernetes gave this Job: durable evidence of this launch, recorded with the run,
        # so a later Job under the same name is never taken for it.
        job_uid = getattr(getattr(created, "metadata", None), "uid", None)
        if isinstance(job_uid, str) and job_uid:
            result["job_uid"] = job_uid
        return result

    async def _launch_authority(self, handle) -> str | None:
        """The workload log collector's launch authority for a new Job (review round 2, finding 8), read through the
        launch's own handle with the one binding verification (``_verified_binding``): bioAF's admission policy
        binding's UID on EKS, else None (GKE collects natively; without bioAF's binding the Job is launched
        unlabeled and its head log is simply not exported)."""
        if not _on_eks():
            return None
        try:
            admission = _bound_api(handle, client.AdmissionregistrationV1Api)
            uid = await asyncio.to_thread(_verified_binding, admission)
        except Exception as exc:
            logger.warning(
                "Launch authority not read (error_type=%s); the head log is not exported", type(exc).__name__
            )
            return None
        return uid or None

    def _resolve_nextflow_launch(
        self,
        spec: NextflowJobSpec,
        job_name: str,
        has_gcs_secret: bool,
        on_aws: bool,
        storage,
        *,
        cfg,
        launch_id: str | None = None,
    ) -> NextflowLaunch:
        """The command, image and executor config for a catalog Nextflow run on this cluster.

        ``cfg`` is the launch's own configuration (its bound handle's) and ``storage`` its one storage adapter: every
        destination (report, trace, work directory, results) comes from these, never from settings or an adapter
        resolved again while the launch runs (review round 4, finding 5)."""
        nf_cfg = cfg or {}
        # Missing, empty or the literal "null": no diagnostic destination, never a guessed bucket.
        raw_bucket = raw_bucket_from_config(nf_cfg)

        # Write the Nextflow HTML report and execution trace directly to the
        # object store (gs:// on GCS, s3:// on S3, via the storage seam) so they
        # persist after the head pod is cleaned up. The keys are the shared layout's.
        report_gcs_path = storage.build_uri(raw_bucket, report_key(job_name, launch_id)) if raw_bucket else ""
        trace_gcs_path = storage.build_uri(raw_bucket, trace_key(job_name, launch_id)) if raw_bucket else ""

        # --outdir is the run's authorized output location in the results bucket,
        # the one the monitor collects from. It fails closed if no results bucket
        # is configured (rather than silently using a pod-local path), and the
        # renderer refuses a spec whose own outdir names anywhere else.
        outdir = self._durable_outdir(spec.experiment_id, spec.run_id, cfg=nf_cfg, storage=storage)

        command = self._build_nextflow_command(
            spec,
            outdir=outdir,
            report_gcs_path=report_gcs_path,
            trace_gcs_path=trace_gcs_path,
            # AWS runs carry an IRSA runner role; default iGenomes off there
            # so schema validation does not 403 on the public ngi-igenomes
            # bucket. GCP has no runner role arn -> False -> unchanged.
            igenomes_ignore=on_aws,
        )

        # Backend-neutral workDir URI (gs:// on GCS, s3:// on S3) via the
        # storage seam, instead of a hardcoded gs:// literal.
        # Per-run, so an abandoned run's intermediates can be identified and deleted.
        # A single shared directory accumulated 2.13 TB across five runs with nothing
        # able to tell one run's garbage from another's live data.
        scratch_work_dir = (
            storage.build_uri(raw_bucket, KubernetesComputeProvider.scratch_work_dir_key(spec.run_id or 0))
            if raw_bucket
            else None
        )
        pipeline_disk_raw = (nf_cfg.get("k8s_pipeline_disk_size_gb") or "").strip()
        # AWS runs use IRSA creds scoped to bioaf-*, so skip nf-schema's live
        # validation of the public igenomes_base default (it 403s). GCP omits.
        config = self._build_nextflow_k8s_config(
            spec.namespace,
            has_gcs_secret,
            scratch_work_dir,
            nf_cfg.get("k8s_pipeline_machine_type"),
            ignore_igenomes_base=on_aws,
            pipeline_disk_gb=int(pipeline_disk_raw) if pipeline_disk_raw.isdigit() else None,
            run_id=spec.run_id or None,
            pipeline_pool=spec.pipeline_pool,
            launch_id=launch_id,
            storage=storage,
        )
        return NextflowLaunch(image=self.NEXTFLOW_IMAGE, command=tuple(command), config=config)

    @staticmethod
    def _verified_uid(job, job_id: str, run_id: int | None, job_uid: str | None) -> str:
        """The Job's UID when it is this run's launch (run label, and the recorded UID if any)."""
        labels = getattr(job.metadata, "labels", None) or {}
        uid = getattr(job.metadata, "uid", None)
        if labels.get(PIPELINE_RUN_LABEL) != str(run_id) or not uid or (job_uid and uid != job_uid):
            raise _JobIdentityMismatch(job_id)
        return uid

    async def _k8s_cancel_job(
        self,
        job_id: str,
        *,
        run_id: int | None = None,
        namespace: str | None = None,
        job_uid: str | None = None,
        launch_id: str | None = None,
    ) -> dict:
        """Delete a Kubernetes Job with background propagation.

        With the run's identity, only this launch's Job is deleted: the Job must carry the run's
        label (and the recorded UID when there is one), and the delete carries that UID as a
        precondition, so a replacement Job under the same name is never deleted, even one created
        between the check and the delete. A Job already gone is nothing to delete.
        """
        await self._ensure_cluster_config_fresh()
        batch_client = await k8s_call(self._get_k8s_batch_client)
        namespace = namespace or "bioaf-pipelines"
        if run_id is None and job_uid is None:
            await k8s_call(
                batch_client.delete_namespaced_job,
                name=job_id,
                namespace=namespace,
                propagation_policy="Background",
            )
        else:
            try:
                job = await k8s_call(batch_client.read_namespaced_job, name=job_id, namespace=namespace)
            except ApiException as exc:
                if exc.status != 404:
                    raise
                job = None
            uid = job_uid
            if job is not None:
                uid = self._verified_uid(job, job_id, run_id, job_uid)
                await k8s_call(
                    batch_client.delete_namespaced_job,
                    name=job_id,
                    namespace=namespace,
                    # In the body: with a body Kubernetes takes the policy from it, and an empty one
                    # orphans a batch/v1 Job's pods (a head pod left running keeps creating tasks).
                    body=client.V1DeleteOptions(
                        propagation_policy="Background", preconditions=client.V1Preconditions(uid=uid)
                    ),
                )
            if uid:
                await self._delete_orphaned_job_pods(namespace, job_id, uid)
        return {
            "job_id": job_id,
            "status": "cancelled",
            "cancelled_at": datetime.now(timezone.utc).isoformat(),
        }

    async def _delete_orphaned_job_pods(self, namespace: str, job_id: str, uid: str) -> None:
        """Delete pods of this launch's Job (by Job name and controller UID) that no Job owns any more.

        A Job deleted without propagation, or by an earlier release, leaves its pods running; the head
        pod then keeps creating task pods. Each is deleted under its own UID; a pod of another launch
        (another controller UID) is never touched. Failures are logged, not raised: the cancel stands.
        """
        try:
            core_client = await k8s_call(self._get_k8s_core_client)
            pods = await k8s_call(
                core_client.list_namespaced_pod, namespace=namespace, label_selector=f"job-name={job_id}"
            )
        except Exception as exc:
            logger.warning("Pods of job %s could not be listed (error_type=%s)", job_id, type(exc).__name__)
            return
        for pod in pods.items or []:
            meta = pod.metadata
            labels = getattr(meta, "labels", None) or {}
            if uid not in (labels.get("controller-uid"), labels.get("batch.kubernetes.io/controller-uid")):
                continue
            if getattr(meta, "deletion_timestamp", None) or not getattr(meta, "uid", None):
                continue
            if any(r.kind == "Job" for r in (getattr(meta, "owner_references", None) or [])):
                continue  # still owned: the Job's own deletion removes it
            try:
                await k8s_call(
                    core_client.delete_namespaced_pod,
                    name=meta.name,
                    namespace=namespace,
                    body=client.V1DeleteOptions(preconditions=client.V1Preconditions(uid=meta.uid)),
                )
                logger.info("Deleted pod %s left behind by job %s", meta.name, job_id)
            except ApiException as exc:
                if exc.status not in (404, 409):
                    logger.warning("Pod %s of job %s was not deleted (status=%s)", meta.name, job_id, exc.status)
            except Exception as exc:
                logger.warning(
                    "Pod %s of job %s was not deleted (error_type=%s)", meta.name, job_id, type(exc).__name__
                )

    async def _k8s_get_job_status(
        self,
        job_id: str,
        *,
        run_id: int | None = None,
        namespace: str | None = None,
        job_uid: str | None = None,
        launch_id: str | None = None,
    ) -> dict:
        """Query the K8s API for Job status and translate to normalized model.

        With the run's identity, a Job of another launch under the same name is not this run's: its
        status is refused (``_JobIdentityMismatch``) rather than reported. The verified UID is
        returned so a run launched before UIDs were recorded can record it.
        """
        await self._ensure_cluster_config_fresh()
        # One handle for the Job and its pods (review round 4, finding 4).
        handle = await self._acquire(core=True, batch=True)
        batch_client, core_client = handle.batch, handle.core
        namespace = namespace or "bioaf-pipelines"

        job = await k8s_call(batch_client.read_namespaced_job, name=job_id, namespace=namespace)
        verified_uid = (
            self._verified_uid(job, job_id, run_id, job_uid) if run_id is not None or job_uid is not None else None
        )

        # Get pod info
        pod_list = await k8s_call(
            core_client.list_namespaced_pod,
            namespace=namespace,
            label_selector=f"job-name={job_id}",
        )
        # The same rule as the live log read: only an unambiguous pod of this launch's Job gives
        # pod evidence (name, node, termination reasons); the Job's own state is kept either way.
        head_pod = _select_head_pod(pod_list.items or [], verified_uid, job_id)
        pod_name = head_pod.metadata.name if head_pod is not None else None
        node_name = head_pod.spec.node_name if head_pod is not None else None

        # Determine status from Job conditions
        status = "queued"
        if job.status.conditions:
            for condition in job.status.conditions:
                if condition.type == "Complete" and condition.status == "True":
                    status = "completed"
                    break
                if condition.type == "Failed" and condition.status == "True":
                    status = "failed"
                    break
        elif job.status.active and job.status.active > 0:
            status = "running"

        result = {
            "job_id": job_id,
            "status": status,
            "pod_name": pod_name,
            "node_name": node_name,
        }
        if verified_uid:
            result["job_uid"] = verified_uid

        # Include container termination details when job has failed
        if status == "failed" and head_pod is not None:
            termination_reasons = []
            pod = head_pod
            for cs in pod.status.container_statuses or []:
                terminated = getattr(cs.state, "terminated", None)
                if terminated:
                    termination_reasons.append(
                        {
                            "container": cs.name,
                            "exit_code": terminated.exit_code,
                            "reason": terminated.reason or "",
                        }
                    )
            result["termination_reasons"] = termination_reasons

        return result

    async def _k8s_list_jobs(self, filters: dict | None = None) -> list[dict]:
        """List K8s Jobs in the pipeline namespace."""
        await self._ensure_cluster_config_fresh()
        batch_client = await k8s_call(self._get_k8s_batch_client)
        namespace = "bioaf-pipelines"

        job_list = await k8s_call(
            batch_client.list_namespaced_job,
            namespace=namespace,
            label_selector="bioaf.io/pool=pipelines",
        )

        jobs = []
        for job in job_list.items:
            jobs.append(
                {
                    "job_id": job.metadata.name,
                    "status": "running" if job.status.active else "completed",
                    "created_at": job.metadata.creation_timestamp.isoformat()
                    if job.metadata.creation_timestamp
                    else None,
                }
            )
        return jobs

    # -- Retained diagnostics ------------------------------------------------------------------
    #
    # A Pipeline Run's system log, report and trace outlive its head pod (the finished Job's TTL
    # removes it after an hour). The log is saved by the backend from the head pod; Nextflow writes
    # the report and trace itself. All three live in the RAW store at the keys in
    # ``run_diagnostics_layout`` and are read and written through the selected storage adapter,
    # so GKE and EKS share one path and no Google client is built on EKS.

    def _raw_binding(self, settings: Mapping[str, Any]) -> _RawBinding | None:
        """The RAW destination ``settings`` name, bound once for one diagnostic operation (review round 7, finding 2):
        the storage adapter, the bucket and the cluster instance the same settings name. None without a RAW bucket."""
        from app.adapters.registry import get_storage_adapter

        bucket = raw_bucket_from_config(dict(settings))
        if bucket is None:
            return None
        instance = self._gke.instance_of(*self._gke._cluster_fingerprint(dict(settings)))
        return _RawBinding(storage=get_storage_adapter(), bucket=bucket, instance=instance)

    async def _bind_raw(self) -> _RawBinding | None:
        """This operation's RAW binding from freshly read settings; None when they cannot be read or name no bucket."""
        from app.adapters.kubernetes.connection import frozen_config

        if not await self._fresh_settings():
            return None
        return self._raw_binding(frozen_config(self._cluster_config))

    async def _raw_still_bound(self, raw: _RawBinding) -> bool:
        """Whether the stored settings, read again, still name ``raw``'s bucket and cluster: checked right before a
        write, so a capture never lands in a bucket another cluster's settings name (review round 7, finding 2)."""
        now = await self._bind_raw()
        return now is not None and (now.bucket, now.instance) == (raw.bucket, raw.instance)

    async def _fresh_settings(self) -> bool:
        """Reload the cluster settings (the one RAW source). False when they cannot be read."""
        try:
            await self._ensure_cluster_config_fresh()
            return True
        except Exception as exc:
            logger.warning("Cluster settings could not be refreshed (error_type=%s)", type(exc).__name__)
            return False

    async def _read_retained(
        self, key_for, job_id: str, *, strict: bool = False, launch_id: str | None = None
    ) -> RetainedText:
        # One RAW binding for the read (review round 7, finding 2), from freshly loaded settings.
        raw = await self._bind_raw()
        if raw is None:
            return RetainedText(RetainedOutcome.UNAVAILABLE)
        try:
            uri = raw.uri(key_for(job_id, launch_id))
        except ValueError:
            return RetainedText(RetainedOutcome.UNAVAILABLE)
        from app.adapters.storage import retained_text

        return await read_retained_text(raw.storage, uri, max_bytes=retained_text.DIAGNOSTIC_MAX_BYTES, strict=strict)

    async def _head_pod(
        self, job_id: str, namespace: str, run_id: int | None, job_uid: str | None = None, *, handle=None
    ):
        """The run's head pod and the core client to read it with, or None.

        With ``run_id`` the Job must carry that run's label and the pod must be owned by that Job's
        UID; a Job of another run under the recorded name raises ``_JobIdentityMismatch`` so no
        source keyed by the name is consulted. Without it (legacy callers) only an unambiguous single
        pod of the Job is used. Two candidate pods are ambiguous: neither is picked. A terminated
        pod is allowed: its log is the diagnostic. Cluster failures return None so retained storage
        can still answer.
        """
        try:
            if handle is None:
                await self._ensure_cluster_config_fresh()
                # One handle for the Job check and the pod listing (review round 4, finding 4): never two clusters.
                handle = await self._acquire(core=True, batch=run_id is not None)
            core_client, batch_client = handle.core, handle.batch
            uid = None
            if run_id is not None:
                try:
                    job = await k8s_call(batch_client.read_namespaced_job, name=job_id, namespace=namespace)
                except ApiException as exc:
                    if exc.status == 404:
                        return None
                    raise
                uid = self._verified_uid(job, job_id, run_id, job_uid)
            pod_list = await k8s_call(
                core_client.list_namespaced_pod, namespace=namespace, label_selector=f"job-name={job_id}"
            )
        except _JobIdentityMismatch:
            raise
        except Exception as exc:
            logger.warning("Could not look up the head pod of %s (error_type=%s)", job_id, type(exc).__name__)
            return None
        pod = _select_head_pod(pod_list.items or [], uid, job_id)
        if pod is None:
            return None
        return core_client, pod, uid

    async def _read_head_log(self, core_client, pod, namespace: str) -> str | None:
        try:
            return _pod_log_to_text(
                await k8s_call(
                    core_client.read_namespaced_pod_log,
                    name=pod.metadata.name,
                    namespace=namespace,
                    container=HEAD_CONTAINER,
                )
            )
        except Exception as exc:
            logger.warning(
                "Could not read logs from %s (error_type=%s); trying retained sources",
                pod.metadata.name,
                type(exc).__name__,
            )
            return None

    async def _k8s_get_job_logs(
        self,
        job_id: str,
        *,
        run_id: int | None = None,
        namespace: str | None = None,
        job_uid: str | None = None,
        launch_id: str | None = None,
    ) -> str:
        """The head pod's log, else the workload log service, else the saved log, else pod status.

        Live pod first (a successful empty answer is the answer), then GKE Cloud Logging (GKE only,
        selected by the resolved cluster backend), then the copy saved to the RAW store, then the
        pod's termination details. A failure in any step falls through to the next; a Job that
        belongs to another run stops the search.
        """
        namespace = namespace or "bioaf-pipelines"
        # One binding for the whole diagnostic operation (review round 5, finding 2; round 6, finding 4): the settings
        # are refreshed once and bound as one immutable snapshot before any client is acquired. The retained fallback
        # reads that snapshot's destination, so it stays available when no cluster client can be built. A client that
        # is built must reach the snapshot's cluster instance; one that reaches another (or an acquisition that cannot
        # settle on one) is conflicting evidence, and neither the cluster nor the retained log service is asked.
        # Settings that cannot be read are not verified either: only the saved log (with its own authorization) can
        # answer.
        from app.adapters.kubernetes.connection import ClusterTargetMismatch, frozen_config

        head = None
        config: Mapping[str, Any] | None = None
        raw: _RawBinding | None = None
        bound = await self._fresh_settings()
        if bound:
            settings = frozen_config(self._cluster_config)
            # The saved copy is read from the RAW destination this same snapshot names (review round 7, finding 2).
            raw = self._raw_binding(settings)
            instance = self._gke.instance_of(*self._gke._cluster_fingerprint(settings))
            config = settings
            try:
                handle = await self._acquire(core=True, batch=run_id is not None)
            except ClusterTargetMismatch:
                logger.warning(
                    "The cluster client for job %s changed while it was acquired; no log source is read", job_id
                )
                handle, config = None, None
            except Exception as exc:
                logger.warning("No cluster client for job %s (error_type=%s)", job_id, type(exc).__name__)
                handle = None
            reached = getattr(handle, "instance", None) if handle is not None else None
            if instance and reached and reached != instance:
                logger.warning("The cluster client for job %s reaches another cluster; no log source is read", job_id)
                handle, config = None, None
            elif handle is not None and not _reaches(handle, instance):
                # No positive evidence that the client is on the snapshot's cluster (review round 8, finding 2): the
                # cluster is not asked; the retained and saved copies (bound to the snapshot) still answer.
                logger.warning("The cluster for job %s could not be verified; its live log is not read", job_id)
                handle = None
            if handle is not None:
                try:
                    head = await self._head_pod(job_id, namespace, run_id, job_uid, handle=handle)
                except _JobIdentityMismatch:
                    logger.warning("Job %s does not belong to run %s; no log source is read", job_id, run_id)
                    return _no_logs_message(job_id)

        if head is not None:
            logs = await self._read_head_log(head[0], head[1], namespace)
            if logs is not None:
                return logs

        if config:
            launch = RecordedLaunch(
                job_name=job_id,
                namespace=namespace,
                run_id=run_id,
                job_uid=job_uid,
                launch_id=launch_id,
                pod_uid=getattr(getattr(head[1], "metadata", None), "uid", None) if head is not None else None,
            )
            cloud_logs = await self._cloud_logging(launch, config)
            if cloud_logs:
                return cloud_logs

        saved = (
            await self._read_saved_log(job_id, run_id, job_uid, launch_id, raw=raw)
            if bound
            else await self._read_saved_log(job_id, run_id, job_uid, launch_id)
        )
        if saved is not None:
            return saved

        if head is not None:
            return self._extract_pod_termination_info(head[1])

        return _no_logs_message(job_id)

    async def _k8s_persist_job_logs(
        self,
        job_id: str,
        *,
        run_id: int | None = None,
        namespace: str | None = None,
        job_uid: str | None = None,
        launch_id: str | None = None,
    ) -> bool:
        """Save the head pod's log to the RAW store while the pod exists. True when it is retained.

        Only a log read from the verified head pod is saved (never fallback text). The save is
        create-only: a destination already holding exactly these bytes is the same save; any other
        object there is preserved and the save reports False.
        """
        namespace = namespace or "bioaf-pipelines"
        # One binding for the whole capture (review round 7, finding 2): the settings are read once, and the RAW
        # destination (storage, bucket) and the cluster they name are bound together. The head pod is looked up only
        # on a client of that cluster. Right before the write the settings are read again and must still name the
        # same bucket and cluster; otherwise (or when they cannot be read) nothing is written.
        try:
            pipeline_log_key(job_id, launch_id)
        except ValueError:
            return False
        raw = await self._bind_raw()
        if raw is None:
            return False
        try:
            handle = await self._acquire(core=True, batch=run_id is not None)
        except Exception as exc:
            logger.warning(
                "No cluster client for job %s (error_type=%s); its log is not saved", job_id, type(exc).__name__
            )
            return False
        if not _reaches(handle, raw.instance):
            logger.warning("The cluster for job %s could not be verified as its RAW settings' own; not saved", job_id)
            return False
        try:
            head = await self._head_pod(job_id, namespace, run_id, job_uid, handle=handle)
        except _JobIdentityMismatch:
            logger.warning("Job %s does not belong to run %s; its log is not saved", job_id, run_id)
            return False
        if head is None:
            return False
        logs = await self._read_head_log(head[0], head[1], namespace)
        if not logs:
            return False
        uri = raw.uri(pipeline_log_key(job_id, launch_id))

        # The saved log records the launch it came from, so a later run that reuses the run id and
        # Job name can never be shown it (review finding 1).
        live_uid = head[2]
        metadata = {"bioaf-job-uid": live_uid, "bioaf-run-id": str(run_id)} if run_id is not None and live_uid else None
        if metadata is not None:
            # The report and trace Nextflow wrote for this launch (it wrote them before the pod
            # ended), so later reads serve exactly those versions or refuse (follow-up finding 1).
            metadata.update(await self._artifact_versions(raw, job_id, launch_id))
        if not await self._raw_still_bound(raw):
            logger.warning("The RAW settings for job %s changed during its capture; its log is not saved", job_id)
            return False
        outcome = await save_retained_text(raw.storage, uri, logs.encode("utf-8"), metadata=metadata)
        logger.info("Pipeline log capture for job %s: %s", job_id, outcome.value)
        return outcome.retained

    async def _artifact_versions(self, raw: _RawBinding, job_id: str, launch_id: str | None = None) -> dict[str, str]:
        """``bioaf-{report,trace}-version`` / ``-size`` for the objects now at this Job's keys in the capture's own
        RAW binding (both in one bucket); ``absent`` when there is none. An object that cannot be checked records
        ``unchecked``."""
        recorded: dict[str, str] = {}
        for name, key_for in (("report", report_key), ("trace", trace_key)):
            uri = raw.uri(key_for(job_id, launch_id))
            try:
                identity = await raw.storage.object_identity(uri)
            except StorageObjectNotFound:
                recorded[f"bioaf-{name}-version"] = "absent"
                continue
            except Exception as exc:
                # Recorded as unchecked, not left out: a lookup that failed is refused later, unlike
                # a capture from before versions were recorded (third review, finding 3).
                logger.warning("The %s for job %s was not checked (error_type=%s)", name, job_id, type(exc).__name__)
                recorded[f"bioaf-{name}-version"] = "unchecked"
                continue
            recorded[f"bioaf-{name}-version"] = identity.version
            recorded[f"bioaf-{name}-size"] = str(identity.size_bytes)
        return recorded

    async def _read_saved_log(
        self,
        job_id: str,
        run_id: int | None,
        job_uid: str | None,
        launch_id: str | None = None,
        *,
        raw: _RawBinding | None | object = _UNBOUND,
    ) -> str | None:
        """The saved head pod log when it is readable and belongs to this launch, else None.

        A log saved by this release records its launch (``bioaf-job-uid``, ``bioaf-run-id``). A run
        with a recorded Job UID reads only a log of that UID. A run launched before UIDs were
        recorded reads a log of its own run id, or a log saved before launches were recorded.
        ``raw``: the diagnostic operation's RAW binding (review round 7, finding 2), None when its settings name no
        RAW bucket; an operation that bound no settings passes none, and the read binds its own from a fresh read.
        """
        if raw is _UNBOUND:
            raw = await self._bind_raw()
        if not isinstance(raw, _RawBinding):
            return None
        try:
            uri = raw.uri(pipeline_log_key(job_id, launch_id))
        except ValueError:
            return None
        saved = await read_retained_object(raw.storage, uri)
        if saved.outcome is not RetainedOutcome.FOUND:
            return None
        if not saved_log_belongs(saved.metadata, run_id, job_uid):
            logger.warning("Saved log for job %s belongs to another launch than run %s; not shown", job_id, run_id)
            return None
        return saved.text

    async def _read_gcs_report(self, job_id: str, launch_id: str | None = None) -> str:
        """The Nextflow HTML report from the RAW store, or '' when it is not readable in full."""
        report = await self._read_retained(report_key, job_id, launch_id=launch_id)
        return report.text if report.usable and report.text is not None else ""

    async def _cloud_logging(self, launch: RecordedLaunch, config: Mapping[str, Any]) -> str | None:
        """The retained read, bounded as a whole by one absolute deadline: past it the run page falls back.

        Credentials are acquired first (bounded, single-flight in the credential BAL) within the same deadline the
        read then uses; the blocking read runs in a worker thread that checks that deadline and a stop signal at
        every entry and page, so a read the caller gave up on (timed out or cancelled) stops at its next page and
        frees its slot. At most ``RETAINED_READ_WORKERS`` reads are ever outstanding.
        """
        from app.adapters.compute.retained_logs import RetainedLogUnavailable

        job_id = launch.job_name
        # Review round 2, finding 2: the source, configuration and scope are bound once, before credentials, and
        # carried unchanged to every page. A launch with no eligible scope acquires nothing.
        binding = self._bind_retained(launch, config)
        if binding is None:
            return None
        if not _RETAINED_READS.acquire(blocking=False):
            logger.warning("Retained workload log for job %s not read (outcome=busy)", job_id)
            return None
        deadline = time.monotonic() + CLOUD_LOGGING_DEADLINE_SECONDS
        try:
            context = await asyncio.wait_for(binding.source.prepare(binding.config), CLOUD_LOGGING_DEADLINE_SECONDS)
        except (asyncio.TimeoutError, RetainedLogUnavailable) as exc:
            _RETAINED_READS.release()
            category = getattr(getattr(exc, "category", None), "value", "timeout")
            logger.warning("Retained workload log for job %s not used (outcome=%s)", job_id, category)
            return None
        except BaseException:
            _RETAINED_READS.release()
            raise
        stop = threading.Event()

        def read() -> str | None:
            try:
                return self._read_bound(binding, context=context, deadline=deadline, stop=stop)
            finally:
                _RETAINED_READS.release()

        try:
            # Owned work under a key of its own: distinct authorized reads are never coalesced.
            return await _RETAINED_READERS.run(object(), read, timeout=max(0.0, deadline - time.monotonic()))
        except TimeoutError:
            stop.set()
            logger.warning("Retained workload log for job %s did not answer in time; not used", job_id)
            return None
        except BaseException:
            stop.set()
            raise

    def _retained_log_source(self) -> RetainedLogSource | None:
        """This installation's retained-log source, bound once from the resolved cluster backend.

        Never inferred from a project ID, a direct log handler or a deployment output.
        """
        from app.platform.cloud_provider import backend_for

        backend = backend_for("cluster_auth")
        if self._retained_source_backend != backend:
            self._retained_source_backend = backend
            self._retained_source = _retained_log_source_for(backend)
        return self._retained_source

    def _bind_retained(self, launch: RecordedLaunch, config: Mapping[str, Any]) -> RetainedBinding | None:
        """The one binding of a retained read: this installation's source, an immutable copy of ``config`` (the
        diagnostic operation's own, bound once with its cluster) and the scope it gives the recorded launch (its
        destination included). None when no source or scope applies.
        """
        source = self._retained_log_source()
        if source is None:
            return None
        config = MappingProxyType(dict(config or {}))
        since = datetime.now(timezone.utc) - timedelta(days=CLOUD_LOGGING_LOOKBACK_DAYS)
        scope = source.scope(config, launch, since)
        if scope is None:
            return None
        return RetainedBinding(source, config, scope)

    def _read_bound(
        self,
        binding: RetainedBinding,
        *,
        context=None,
        deadline: float | None = None,
        stop: threading.Event | None = None,
    ) -> str | None:
        """Read one bound retained log (blocking, run off the loop). The shared ``read_retained`` owns the deadline,
        limits, ordering, attribution and completeness; a result over a bound or after a failure is not returned."""
        read = read_retained(
            binding.source,
            binding.config,
            binding.scope,
            RetainedLogLimits(CLOUD_LOGGING_DEADLINE_SECONDS, CLOUD_LOGGING_MAX_ENTRIES, CLOUD_LOGGING_MAX_BYTES),
            page_size=CLOUD_LOGGING_PAGE_SIZE,
            context=context,
            deadline=deadline,
            stop=stop,
        )
        if read.text is None and read.outcome not in ("empty", "unconfigured"):
            logger.warning(
                "Retained workload log for job %s not used (outcome=%s)", binding.scope.job_name, read.outcome
            )
        return read.text

    def _read_cloud_logging(self, job_id: str, namespace: str = "bioaf-pipelines", job_uid: str | None = None):
        """Bind and read a retained log without acquired credentials (a source whose ``prepare`` acquires nothing)."""
        binding = self._bind_retained(
            RecordedLaunch(job_name=job_id, namespace=namespace, job_uid=job_uid), self._cluster_config or {}
        )
        return self._read_bound(binding) if binding is not None else None

    async def _k8s_get_job_progress(
        self, job_id: str, *, expected: ObjectIdentity | None = None, launch_id: str | None = None
    ) -> dict:
        """Read the Nextflow trace from the RAW store and return normalized progress.

        Nextflow writes the trace when the run ends, so this only has data after completion or
        failure. Only a complete, decodable trace is parsed (exactly ``expected`` when given);
        anything else is no progress, never a partial one.
        """
        if expected is not None:
            text = await self._read_exact(expected, strict=True)
            if not text:
                return {"percent_complete": 0.0, "processes": []}
            return self._parse_trace_to_progress(text)
        trace = await self._read_retained(trace_key, job_id, strict=True, launch_id=launch_id)
        if trace.outcome is not RetainedOutcome.FOUND or trace.text is None:
            return {"percent_complete": 0.0, "processes": []}
        return self._parse_trace_to_progress(trace.text)

    async def _read_exact(self, expected: ObjectIdentity, *, strict: bool = False) -> str | None:
        """Exactly the recorded version of a retained artifact as text, or None (replaced, absent,
        refused or not text), with the shared retained-read outcomes. Never a different version."""
        from app.adapters.registry import get_storage_adapter

        exact = await read_retained_version(get_storage_adapter(), expected, strict=strict)
        return exact.text if exact.usable else None

    @staticmethod
    def _parse_trace_to_progress(content: str) -> dict:
        """Parse Nextflow trace TSV content into normalized progress structure.

        Delegates to the shared ``app.pipeline.nextflow_trace`` parser (the
        single source of truth shared with the pipeline monitor).
        """
        return nextflow_trace.parse_trace_to_progress(content)

    @staticmethod
    def _extract_pod_termination_info(pod) -> str:
        """Build a log message from pod container status when logs are unavailable."""
        lines = [f"Pod {pod.metadata.name} - phase: {pod.status.phase}"]

        for cs in pod.status.container_statuses or []:
            terminated = getattr(cs.state, "terminated", None)
            if terminated:
                lines.append(f"Container '{cs.name}': exit_code={terminated.exit_code}, reason={terminated.reason}")
                if terminated.message:
                    lines.append(f"  message: {terminated.message}")

            waiting = getattr(cs.state, "waiting", None)
            if waiting and waiting.reason:
                lines.append(f"Container '{cs.name}' waiting: {waiting.reason}")
                if waiting.message:
                    lines.append(f"  message: {waiting.message}")

        for cs in pod.status.init_container_statuses or []:
            terminated = getattr(cs.state, "terminated", None)
            if terminated and terminated.exit_code != 0:
                lines.append(
                    f"Init container '{cs.name}': exit_code={terminated.exit_code}, reason={terminated.reason}"
                )

        return "\n".join(lines)

    # EKS control-plane and node-group states, in the neutral (GKE-named) vocabulary the stack view uses.
    _EKS_STATUS_MAP = {
        "ACTIVE": "RUNNING",
        "CREATING": "PROVISIONING",
        "PENDING": "PROVISIONING",
        "UPDATING": "RECONCILING",
        "DELETING": "STOPPING",
        "FAILED": "ERROR",
    }
    _EKS_NODEGROUP_STATUS_MAP = {
        "ACTIVE": "RUNNING",
        "CREATING": "PROVISIONING",
        "UPDATING": "RECONCILING",
        "DELETING": "STOPPING",
        "CREATE_FAILED": "ERROR",
        "DELETE_FAILED": "ERROR",
        "DEGRADED": "ERROR",
    }

    async def _eks_cluster_detail(self) -> ClusterDetail:
        """The EKS cluster and its managed node groups (desired size as the current count)."""
        from app.adapters.eks_control_plane import aws as eks

        await self._gke.load_cluster_config()
        cfg = self._gke._cluster_config or {}
        name = _resolve_cfg(cfg, "gke_cluster_name", "GKE_CLUSTER_NAME")
        region = _resolve_cfg(cfg, "aws_region", "AWS_REGION")
        if not name:
            raise ClusterLocationUnknown(
                "EKS cluster identity not configured (gke_cluster_name missing). Re-run compute deploy to populate "
                "platform_config."
            )
        raw = await asyncio.to_thread(eks.cluster_with_node_groups, name, region or None)
        pools = []
        for group in raw["nodegroups"]:
            scaling = group.get("scalingConfig") or {}
            types = group.get("instanceTypes") or []
            group_name = group.get("nodegroupName", "")
            pools.append(
                NodePoolStatus(
                    name=group_name,
                    machine_type=types[0] if types else None,
                    min_nodes=scaling.get("minSize"),
                    max_nodes=scaling.get("maxSize"),
                    # desiredSize is what the group should maintain, not what runs: count the Ready nodes.
                    current_nodes=await self._ready_nodes(f"{self._EKS_NODE_GROUP_LABEL}={group_name}"),
                    # What the autoscaler wants now (its Auto Scaling group), not the node group's initial size.
                    desired_nodes=group.get("asgDesiredCapacity"),
                    spot=group.get("capacityType") == "SPOT",
                    status=self._EKS_NODEGROUP_STATUS_MAP.get(group.get("status", ""), "UNKNOWN"),
                )
            )
        observed = [p.current_nodes for p in pools]
        return ClusterDetail(
            name=raw["cluster"].get("name", name),
            status=self._EKS_STATUS_MAP.get(raw["cluster"].get("status", ""), "UNKNOWN"),
            node_count=None if None in observed else sum(n or 0 for n in observed),
            node_pools=pools,
        )

    async def _ready_nodes(self, label_selector: str) -> int | None:
        """How many nodes matching ``label_selector`` are Ready, or None when they could not be read."""
        try:
            core = await k8s_call(self._get_k8s_core_client)
            nodes = await k8s_call(core.list_node, label_selector=label_selector)
        except Exception as exc:
            logger.warning("Could not read nodes for %s (error_type=%s)", label_selector, type(exc).__name__)
            return None
        return sum(
            1
            for node in nodes.items or []
            if any(c.type == "Ready" and c.status == "True" for c in (node.status.conditions or []))
        )

    async def _k8s_get_cluster_status(self) -> dict:
        """Query the cluster's control plane (GKE, or EKS on AWS) for real cluster status."""
        if _on_eks():
            detail = await self._eks_cluster_detail()
            return {
                "controller_status": "running" if detail.status == "RUNNING" else detail.status.lower(),
                "node_pools": [
                    {**p.model_dump(), "status": "running" if p.status == "RUNNING" else p.status}
                    for p in detail.node_pools
                ],
                "total_nodes": detail.node_count,
                "active_nodes": detail.node_count,
                "queue_depth": 0,
                "health": "healthy" if detail.status == "RUNNING" else "degraded",
            }
        cluster_path = await self._gke_cluster_path()

        gke_client = self._get_gke_client()
        cluster = gke_client.get_cluster(name=cluster_path)

        node_pools = []
        total_nodes = 0
        for pool in cluster.node_pools:
            pool_status = self._GKE_STATUS_MAP.get(pool.status, "unknown")
            current = pool.initial_node_count
            total_nodes += current
            node_pools.append(
                {
                    "name": pool.name,
                    "machine_type": pool.config.machine_type,
                    "min_nodes": pool.autoscaling.min_node_count,
                    "max_nodes": pool.autoscaling.max_node_count,
                    "current_nodes": current,
                    "status": pool_status.lower() if pool_status == "RUNNING" else pool_status,
                    "spot": pool.config.spot,
                }
            )

        cluster_status_str = self._GKE_STATUS_MAP.get(cluster.status, "unknown")
        health = "healthy" if cluster_status_str == "RUNNING" else "degraded"

        return {
            "controller_status": "running" if cluster_status_str == "RUNNING" else cluster_status_str.lower(),
            "node_pools": node_pools,
            "total_nodes": total_nodes,
            "active_nodes": total_nodes,
            "queue_depth": 0,
            "health": health,
        }

    # On-demand hourly rates (USD) for common GCE machine types.
    # Source: us-central1 pricing as of 2024-Q4. Close enough for cost
    # estimation; exact billing comes from the GCP billing export.
    _GCE_HOURLY_RATES: dict[str, float] = {
        "e2-micro": 0.0084,
        "e2-small": 0.0168,
        "e2-medium": 0.0336,
        "e2-standard-2": 0.0671,
        "e2-standard-4": 0.1342,
        "e2-standard-8": 0.2684,
        "n2-standard-2": 0.0971,
        "n2-standard-4": 0.1942,
        "n2-standard-8": 0.3884,
        "n2-highmem-2": 0.1310,
        "n2-highmem-4": 0.2620,
        "n2-highmem-8": 0.5241,
        "n2-highmem-16": 1.0482,
        "n2-highcpu-4": 0.1416,
        "n2-highcpu-8": 0.2832,
    }

    _SPOT_DISCOUNT = 0.35  # spot VMs are ~65% cheaper on average

    @classmethod
    def _hourly_rate(cls, machine_type: str, spot: bool) -> float:
        """Look up the hourly rate for a GCE machine type."""
        rate = cls._GCE_HOURLY_RATES.get(machine_type, 0.10)
        if spot:
            rate *= cls._SPOT_DISCOUNT
        return round(rate, 4)

    async def _k8s_get_cluster_metrics(self) -> dict:
        """Query GKE API for cluster metrics with cost rate estimates.

        Reads cluster identity (name, project, zone) from platform_config
        so no extra environment variables are needed beyond what the deploy
        script already stores.  Falls back to env vars for compatibility.
        If the GKE API call fails, returns safe zeros so the cost endpoint
        does not 500.
        """

        if _on_eks():
            # No AWS rate source yet (step 13), and these were never measured: leave them unset. The marker keeps
            # the cost sync from reading a missing rate as zero and overwriting today's estimates. No Google call.
            return {
                "cpu_utilization_pct": None,
                "memory_utilization_pct": None,
                "cost_burn_rate_hourly": None,
                "node_pools": [],
                "unavailable": "pricing_unavailable",
            }

        def _fallback(reason: str) -> dict:
            # The existing zero-valued shape, marked so consumers never read it as zero activity.
            return {
                "cpu_utilization_pct": 0.0,
                "memory_utilization_pct": 0.0,
                "cost_burn_rate_hourly": 0.0,
                "node_pools": [],
                "unavailable": reason,
            }

        try:
            cluster_path = await self._gke_cluster_path()
        except ClusterLocationUnknown as exc:
            logger.warning("GKE cluster metrics unavailable: %s", exc)
            return _fallback("cluster_location_unknown")
        except Exception:
            logger.exception("Failed to locate the GKE cluster for metrics")
            return _fallback("provider_unavailable")

        try:
            gke_client = self._get_gke_client()
            cluster = gke_client.get_cluster(name=cluster_path)
        except Exception:
            logger.exception("Failed to fetch GKE cluster metrics")
            return _fallback("provider_unavailable")

        total_cost = 0.0
        node_pools = []
        for pool in cluster.node_pools:
            node_count = pool.initial_node_count
            is_spot = pool.config.spot
            per_node = self._hourly_rate(pool.config.machine_type, is_spot)
            pool_cost = round(per_node * node_count, 4)
            total_cost += pool_cost
            node_pools.append(
                {
                    "name": pool.name,
                    "cpu_utilization_pct": 0.0,
                    "memory_utilization_pct": 0.0,
                    "cost_rate_hourly": pool_cost,
                }
            )

        return {
            "cpu_utilization_pct": 0.0,
            "memory_utilization_pct": 0.0,
            "cost_burn_rate_hourly": round(total_cost, 4),
            "node_pools": node_pools,
        }
