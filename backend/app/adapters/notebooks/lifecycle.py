"""Kubernetes lifecycle operations for one interactive notebook session's resources.

Synchronous: callers run these off the event loop. Every request carries a timeout. Nothing here
writes to the database; callers record the typed outcomes.
"""

from __future__ import annotations

import logging

from kubernetes.client import V1DeleteOptions, V1Preconditions
from kubernetes.client.exceptions import ApiException

from app.adapters.models import NotebookWorkload, ResourceRelease, WorkloadRelease

logger = logging.getLogger("bioaf.adapters.notebooks.lifecycle")


def access_secret_name(session_id) -> str:
    """The per-session Secret holding the IDE's own token, owned by (and deleted with) the Pod."""
    return f"bioaf-notebook-access-{int(session_id)}"


def key_secret_name(session_id) -> str:
    """The per-session Secret holding the Google key as it was at the session's launch (key mode only): immutable,
    owned by (and deleted with) the Pod, so a later rotation never reaches the session's containers."""
    return f"bioaf-notebook-key-{int(session_id)}"


# Each provider request; one release makes at most three per resource (read, delete, confirm).
REQUEST_TIMEOUT_SECONDS = 15.0


def _status(exc: BaseException) -> int | None:
    return exc.status if isinstance(exc, ApiException) else None


def _failure(exc: BaseException) -> str:
    status = _status(exc)
    return f"HTTP {status}" if status is not None else type(exc).__name__


def _same_organization(labels: dict, w: NotebookWorkload) -> bool:
    """A present organization label must name the session's organization; older resources have none."""
    label = labels.get("bioaf.io/organization")
    return label is None or (w.organization_id is not None and label == str(w.organization_id))


def _pod_belongs(pod, w: NotebookWorkload) -> bool:
    labels = (pod.metadata.labels or {}) if pod.metadata else {}
    if w.pod_uid and getattr(pod.metadata, "uid", None) != w.pod_uid:
        return False  # the same labels on another Pod (a replacement) are not this session's Pod
    if w.strict and not w.pod_uid:
        return False  # no UID was recorded for it: labels alone never prove it is this session's
    return _session_labels(labels, w)


def _session_labels(labels: dict, w: NotebookWorkload) -> bool:
    """The session's identifying labels (organization, session, user, type)."""
    return (
        _same_organization(labels, w)
        and labels.get("bioaf.io/session") == str(w.session_id)
        and labels.get("bioaf.io/user") == str(w.user_id)
        and labels.get("bioaf.io/type") == w.session_type
    )


def _service_identity_ok(labels: dict, selector: dict, w: NotebookWorkload) -> bool:
    """The one Service ownership rule: same organization (when labelled), this session, its pod only."""
    session = str(w.session_id)
    return (
        _same_organization(labels, w)
        and labels.get("bioaf.io/session") == session
        and selector == {"bioaf.io/session": session}
    )


def _service_belongs(svc, w: NotebookWorkload) -> bool:
    if w.service_uid and getattr(svc.metadata, "uid", None) != w.service_uid:
        return False  # a replacement Service under the same name
    if w.strict and not w.service_uid:
        return False
    labels = (svc.metadata.labels or {}) if svc.metadata else {}
    selector = (svc.spec.selector or {}) if svc.spec else {}
    return _service_identity_ok(labels, selector, w)


def service_document_belongs(doc: dict, w: NotebookWorkload) -> bool:
    """The same rule applied to a raw API response (as read for its address): its recorded UID included."""
    uid = (doc.get("metadata") or {}).get("uid")
    if w.service_uid and uid != w.service_uid:
        return False  # a replacement Service never supplies the session's address
    if w.strict and not w.service_uid:
        return False
    labels = ((doc.get("metadata") or {}).get("labels")) or {}
    selector = ((doc.get("spec") or {}).get("selector")) or {}
    return _service_identity_ok(labels, selector, w)


def secret_is_owned(secret, w: NotebookWorkload, secret_uid: str | None = None) -> bool:
    """The per-session Secret rule (access and key Secrets) for a Secret already read (lost-create adoption, owner
    attachment, identity reads): ``secret_uid`` is the one recorded for that Secret, if any."""
    return _secret_belongs(secret, w, secret_uid)


def _secret_belongs(secret, w: NotebookWorkload, secret_uid: str | None) -> bool:
    """The per-session Secrets' rule (access and key): the one workload-Secret rule (``key_secret.secret_owned``:
    bioAF's, the session's labels, and its recorded UID; without one, owned by nothing but the session's recorded
    Pod). A strict workload never accepts one proved by its labels alone."""
    from app.adapters.kubernetes.key_secret import secret_owned

    return secret_owned(
        secret,
        labels_match=lambda labels: _session_labels(labels, w),
        owner_kind="Pod",
        owner_uid=w.pod_uid,
        secret_uid=secret_uid,
        strict=w.strict,
    )


def _labels_only(w: NotebookWorkload) -> NotebookWorkload:
    """``w`` without any recorded UID and not strict: the label rule alone (never an authorization)."""
    return w.model_copy(
        update={
            "pod_uid": None,
            "service_uid": None,
            "access_secret_uid": None,
            "key_secret_uid": None,
            "strict": False,
        }
    )


class ReleaseStep:
    """One resource's release in two parts, so a caller can confirm its authority between them: ``inspect``
    (read and verify; a final outcome, or the UID to delete) and ``delete`` (under that UID's precondition)."""

    def __init__(self, kind, name, read, delete, belongs, w: NotebookWorkload, timeout: float, unrecorded=None):
        self.kind, self.name, self._read, self._delete = kind, name, read, delete
        self._belongs, self._w, self._timeout, self._unrecorded = belongs, w, timeout, unrecorded

    def inspect(self) -> tuple[ResourceRelease | None, str | None]:
        """``(final outcome, None)`` when nothing is to be deleted now, else ``(None, uid)``."""
        kind, name, w = self.kind, self.name, self._w
        try:
            obj = self._read(name=name, namespace=w.namespace, _request_timeout=self._timeout)
        except Exception as exc:
            if _status(exc) == 404:
                return ResourceRelease(state="absent"), None
            logger.warning("Could not read notebook %s %s for session %s: %s", kind, name, w.session_id, _failure(exc))
            return ResourceRelease(state="failed", detail=f"read: {_failure(exc)}"), None
        if not self._belongs(obj):
            if self._unrecorded is not None and self._unrecorded(obj):
                # The session's labels, but no UID was ever recorded for it: not proven, and not a conflict.
                logger.info("Notebook %s %s carries session %s's labels but no recorded UID", kind, name, w.session_id)
                return ResourceRelease(state="unrecorded", detail="its UID was never recorded"), None
            logger.warning(
                "Notebook %s %s does not carry session %s's identity; not deleting it", kind, name, w.session_id
            )
            return ResourceRelease(state="blocked", detail="identity mismatch"), None
        if obj.metadata.deletion_timestamp:
            return ResourceRelease(state="terminating"), None
        return None, obj.metadata.uid

    def delete(self, uid: str | None) -> ResourceRelease:
        """Delete the inspected object under its UID (a replacement since the read is never deleted)."""
        kind, name, w = self.kind, self.name, self._w
        body = V1DeleteOptions(preconditions=V1Preconditions(uid=uid)) if uid else None
        try:
            self._delete(name=name, namespace=w.namespace, body=body, _request_timeout=self._timeout)
        except Exception as exc:
            if _status(exc) == 404:
                return ResourceRelease(state="absent")
            # 409: the UID precondition failed, i.e. it was replaced after the read; re-verify next time.
            logger.warning(
                "Could not delete notebook %s %s for session %s: %s", kind, name, w.session_id, _failure(exc)
            )
            return ResourceRelease(state="failed", detail=f"delete: {_failure(exc)}")
        logger.info("Deletion requested for notebook %s %s (session %s)", kind, name, w.session_id)
        # Absent only when the API server says so; anything else is checked again next time.
        try:
            self._read(name=name, namespace=w.namespace, _request_timeout=self._timeout)
        except Exception as exc:
            if _status(exc) == 404:
                return ResourceRelease(state="absent")
        return ResourceRelease(state="terminating")

    def run(self) -> ResourceRelease:
        final, uid = self.inspect()
        return final if final is not None else self.delete(uid)


def _release_one(kind, name, read, delete, belongs, w: NotebookWorkload, timeout: float, unrecorded=None):
    return ReleaseStep(kind, name, read, delete, belongs, w, timeout, unrecorded).run()


def pod_ownership(core, w: NotebookWorkload, *, request_timeout: float = REQUEST_TIMEOUT_SECONDS) -> str:
    """``owned``, ``absent``, ``foreign`` (another workload holds the name), or ``unknown`` (unreadable)."""
    return pod_ownership_uid(core, w, request_timeout=request_timeout)[0]


def pod_ownership_uid(
    core, w: NotebookWorkload, *, request_timeout: float = REQUEST_TIMEOUT_SECONDS
) -> tuple[str, str | None]:
    """``pod_ownership`` and, when owned, the live Pod's UID (to pin every later command to that Pod)."""
    try:
        pod = core.read_namespaced_pod(name=w.pod_name, namespace=w.namespace, _request_timeout=request_timeout)
    except Exception as exc:
        if _status(exc) == 404:
            return "absent", None
        logger.warning("Could not read notebook pod %s for session %s: %s", w.pod_name, w.session_id, _failure(exc))
        return "unknown", None
    if not _pod_belongs(pod, w):
        return "foreign", None
    return "owned", getattr(pod.metadata, "uid", None)


def service_is_owned(svc, w: NotebookWorkload) -> bool:
    """The Service ownership rule for a Service already read (lost-create reconciliation)."""
    return _service_belongs(svc, w)


def pod_is_owned(pod, w: NotebookWorkload) -> bool:
    """The ownership rule for a pod already read (readiness reads it once for both purposes)."""
    return _pod_belongs(pod, w)


def release_steps(core, w: NotebookWorkload, *, request_timeout: float = REQUEST_TIMEOUT_SECONDS) -> list[ReleaseStep]:
    """The release's deletes (Pod, Service, access Secret, key Secret), each verified and independent, as separate
    steps (each inspect, then delete) so a caller confirms its authority right before each delete is issued
    (``release_session_resources``)."""
    return [
        _pod_step(core, w, request_timeout),
        _service_step(core, w, request_timeout),
        _secret_step(core, w, request_timeout),
        _key_secret_step(core, w, request_timeout),
    ]


def release_workload(core, w: NotebookWorkload, *, request_timeout: float = REQUEST_TIMEOUT_SECONDS) -> WorkloadRelease:
    """Delete the session's pod and Service, each independently; complete only when both are gone."""
    outcomes = {step.kind: step.run() for step in release_steps(core, w, request_timeout=request_timeout)}
    return workload_release(outcomes)


def workload_release(outcomes: dict[str, ResourceRelease]) -> WorkloadRelease:
    """The release's outcome from each step's (keyed by ``ReleaseStep.kind``)."""
    return WorkloadRelease(
        pod=outcomes["pod"],
        service=outcomes["service"],
        secret=outcomes["secret"],
        key_secret=outcomes["key_secret"],
    )


def _pod_step(core, w: NotebookWorkload, request_timeout: float) -> ReleaseStep:
    return ReleaseStep(
        "pod",
        w.pod_name,
        core.read_namespaced_pod,
        core.delete_namespaced_pod,
        lambda p: _pod_belongs(p, w),
        w,
        request_timeout,
        # Unrecorded only when no Pod UID was ever recorded (a recorded one that differs is a conflict).
        unrecorded=(lambda p: _pod_belongs(p, _labels_only(w))) if not w.pod_uid else None,
    )


def _service_step(core, w: NotebookWorkload, request_timeout: float) -> ReleaseStep:
    if not w.service_name:
        # A workload that names no Service (a headless run) has none to release: nothing is read, since a read of an
        # empty name answers with the namespace's Service list, never this session's Service.
        return _NothingToRelease("service")
    return ReleaseStep(
        "service",
        w.service_name,
        core.read_namespaced_service,
        core.delete_namespaced_service,
        lambda s: _service_belongs(s, w),
        w,
        request_timeout,
        unrecorded=(lambda s: _service_belongs(s, _labels_only(w))) if not w.service_uid else None,
    )


class _NothingToRelease(ReleaseStep):
    """A resource this session type never has (RStudio has no access Secret; a headless run has no Service)."""

    def __init__(self, kind: str):
        self.kind = kind

    def inspect(self) -> tuple[ResourceRelease | None, str | None]:
        return ResourceRelease(state="absent"), None


def _secret_step(core, w: NotebookWorkload, request_timeout: float) -> ReleaseStep:
    if w.session_type != "jupyter":
        return _NothingToRelease("secret")
    return ReleaseStep(
        "secret",
        access_secret_name(w.session_id),
        core.read_namespaced_secret,
        core.delete_namespaced_secret,
        lambda s: _secret_belongs(s, w, w.access_secret_uid),
        w,
        request_timeout,
        unrecorded=_secret_unrecorded(w, w.access_secret_uid),
    )


def _secret_unrecorded(w: NotebookWorkload, recorded_uid: str | None):
    """A session Secret carrying its labels but neither a recorded UID nor its recorded Pod as owner: not proven,
    not a conflict either (never deleted; adopted inside a launch window, else left for an operator)."""
    if recorded_uid:
        return None
    return lambda s: _secret_belongs(s, _labels_only(w), None)


def _key_secret_step(core, w: NotebookWorkload, request_timeout: float) -> ReleaseStep:
    # Every session type may carry one (key mode only); absent otherwise.
    return ReleaseStep(
        "key_secret",
        key_secret_name(w.session_id),
        core.read_namespaced_secret,
        core.delete_namespaced_secret,
        lambda s: _secret_belongs(s, w, w.key_secret_uid),
        w,
        request_timeout,
        unrecorded=_secret_unrecorded(w, w.key_secret_uid),
    )


def release_access_secret(core, w: NotebookWorkload, *, request_timeout: float = REQUEST_TIMEOUT_SECONDS):
    """Delete the session's Jupyter access Secret, verified under its recorded identity and its UID.

    Normally deleted with its Pod (owner reference); released here too in case that reference was never
    set (a failed patch, a lost create reply, a failed launch), under the same label rule as the Pod.
    RStudio sessions have none.
    """
    return _secret_step(core, w, request_timeout).run()


# -- launch assessment ---------------------------------------------------------------------------

# Waiting reasons that never resolve by waiting: the pod spec or image reference is wrong.
_PERMANENT_WAITING = {
    "InvalidImageName": "image_pull_failed",
    "ErrImageNeverPull": "image_pull_failed",
    "CreateContainerConfigError": "unknown",
    "CreateContainerError": "unknown",
}
# Registry answers that a retry cannot change (the transient ones, like timeouts, keep retrying).
_PERMANENT_PULL_SIGNALS = ("manifest unknown", "not found", "unauthorized", "denied", "forbidden", "403", "404")
_PULL_RETRY_REASONS = ("ErrImagePull", "ImagePullBackOff")
_MAX_MESSAGE = 500


class PodAssessment:
    """``state``: starting, ready, uncertain, or failed (with a safe ``reason`` and ``message``)."""

    __slots__ = ("state", "reason", "message", "waiting_reason")

    def __init__(self, state: str, reason: str | None = None, message: str | None = None, waiting_reason=None):
        self.state = state
        self.reason = reason
        self.message = message[:_MAX_MESSAGE] if message else message
        self.waiting_reason = waiting_reason


def _set(value) -> bool:
    """A real timestamp or value (not absent, and not a test double's auto-attribute)."""
    from datetime import datetime

    return isinstance(value, (str, datetime))


def _named(statuses, name: str):
    return next((s for s in statuses or [] if getattr(s, "name", None) == name), None)


def assess_pod(pod, events: list[dict], *, container: str = "notebook") -> PodAssessment:
    """Where an interactive session's pod is in its startup, from the pod and its current events."""
    from app.adapters.failure_classification import classify_pod_failure

    meta = pod.metadata
    status = pod.status
    if _set(getattr(meta, "deletion_timestamp", None)):
        return PodAssessment("failed", "unknown", "The session's workload is being deleted.")
    phase = getattr(status, "phase", None)
    if phase == "Unknown":
        return PodAssessment("uncertain")

    for init in getattr(status, "init_container_statuses", None) or []:
        term = getattr(init.state, "terminated", None) if init.state else None
        if term is not None and term.exit_code not in (0, None):
            return PodAssessment(
                "failed", "unknown", f"Session setup step {init.name} failed ({term.reason or 'error'})."
            )

    main = _named(getattr(status, "container_statuses", None), container)
    state = getattr(main, "state", None) if main else None
    term = getattr(state, "terminated", None) if state else None
    if phase in ("Failed", "Succeeded") or term is not None:
        why = getattr(term, "reason", None) if term is not None else None
        exit_code = getattr(term, "exit_code", None) if term is not None else None
        # The image has no executable for the tool (126/127 from the shell, or the runtime could not
        # start the command): a plain, actionable reason instead of a generic stop (plan 03.5C).
        if exit_code in (126, 127) or why in ("StartError", "ContainerCannotRun"):
            return PodAssessment(
                "failed",
                "incompatible_image",
                "This environment cannot start the selected tool. Choose an environment built for it.",
            )
        if why == "OOMKilled":
            return PodAssessment("failed", "oom_killed", "The notebook ran out of memory (OOMKilled).")
        reason, message = classify_pod_failure(
            [e for e in events if (e.get("reason") or "") not in ("TriggeredScaleUp", "Scheduled", "Pulling", "Pulled")]
        )
        detail = why or phase or "exited"
        return PodAssessment("failed", reason, f"The notebook container stopped before it was ready ({detail}).")

    waiting = getattr(state, "waiting", None) if state else None
    waiting_reason = getattr(waiting, "reason", None) if waiting else None
    if waiting_reason in _PERMANENT_WAITING:
        return PodAssessment(
            "failed",
            _PERMANENT_WAITING[waiting_reason],
            f"The notebook container cannot start ({waiting_reason}).",
            waiting_reason,
        )
    if waiting_reason in _PULL_RETRY_REASONS:
        for e in events:
            message = (e.get("message") or "").lower()
            if "pull" in message and any(sig in message for sig in _PERMANENT_PULL_SIGNALS):
                return PodAssessment(
                    "failed", "image_pull_failed", "The notebook image cannot be downloaded.", waiting_reason
                )

    running = bool(getattr(state, "running", None)) if state else False
    ready = any(
        getattr(c, "type", None) == "Ready" and getattr(c, "status", None) == "True"
        for c in getattr(status, "conditions", None) or []
    )
    if phase == "Running" and running and ready:
        return PodAssessment("ready")
    return PodAssessment("starting", waiting_reason=waiting_reason)


# -- containment (plan 03.5F): the session's own Service, read and changed through the BAL ------------


def pod_mounts_api_token(core, workload, timeout) -> bool:
    try:
        pod = core.read_namespaced_pod(name=workload.pod_name, namespace=workload.namespace, _request_timeout=timeout)
    except Exception:
        return True  # unknown: assume the old default (mounted)
    return getattr(pod.spec, "automount_service_account_token", None) is not False


def contain_service(core, workload, apply: bool, timeout: float) -> tuple[bool | None, bool, str]:
    if not workload.service_name:
        return False, False, "no Service"  # a workload that names none (a read of an empty name lists every Service)
    try:
        svc = core.read_namespaced_service(
            name=workload.service_name, namespace=workload.namespace, _request_timeout=timeout
        )
    except Exception as exc:
        status = getattr(exc, "status", None)
        if status == 404:
            return False, False, "no Service"
        return None, False, f"Service could not be read ({status or type(exc).__name__})"
    if not _service_belongs(svc, workload):
        return None, False, "Service not verified as this session's own; left unchanged"
    if (svc.spec.type or "ClusterIP") != "LoadBalancer":
        return False, False, "no public listener"
    if not apply:
        return True, False, "public LoadBalancer without notebook authentication"
    svc.spec.type = "ClusterIP"
    for port in svc.spec.ports or []:
        port.node_port = None
    svc.spec.external_traffic_policy = None
    for attr in (
        "load_balancer_ip",
        "load_balancer_source_ranges",
        "load_balancer_class",
        "allocate_load_balancer_node_ports",
        "health_check_node_port",
    ):
        if hasattr(svc.spec, attr):
            setattr(svc.spec, attr, None)
    svc.status = None
    try:
        # resource_version from the read: refused (409) if the Service changed meanwhile.
        core.replace_namespaced_service(
            name=workload.service_name, namespace=workload.namespace, body=svc, _request_timeout=timeout
        )
    except Exception as exc:
        return True, False, f"Service could not be changed ({getattr(exc, 'status', None) or type(exc).__name__})"
    return True, True, "public listener removed; the session keeps running"
