"""The identity of a pipeline run's head pod, defined once (review round 4, finding 7).

A head pod is the Job's pod whose container named ``HEAD_CONTAINER`` runs the pipeline. It belongs to exactly one
Job: its owner references name a single controlling Job, with a nonempty name and UID. The Job manifest names the
container (``k8s_manifest``), the live selector and the capture select pods by the controlling Job
(``kubernetes._select_head_pod``), terminal access opens the container (``exec_access``), the EKS export filter applies
the same rule to the metadata Fluent Bit attaches (``log_collector._lua``, generated from these definitions), and a
retained read scopes its entries to the container (``retained_logs.RetainedLogScope``).
"""

from __future__ import annotations

from typing import Any

HEAD_CONTAINER = "pipeline"


def _field(reference: Any, name: str) -> Any:
    if isinstance(reference, dict):
        return reference.get(name)
    return getattr(reference, name, None)


def controlling_job(owner_references: Any) -> tuple[str, str] | None:
    """The (name, uid) of the one Job that controls a pod, from its owner references (SDK objects or the mappings
    Fluent Bit and the API return), or None: no controlling Job, more than one, or one without a nonempty name or
    UID. Ambiguous or incomplete ownership never attributes a pod to a Job."""
    if not isinstance(owner_references, (list, tuple)):
        return None
    controllers = [r for r in owner_references if _field(r, "kind") == "Job" and _field(r, "controller") is True]
    if len(controllers) != 1:
        return None
    name, uid = _field(controllers[0], "name"), _field(controllers[0], "uid")
    if not isinstance(name, str) or not name or not isinstance(uid, str) or not uid:
        return None
    return name, uid


def is_head_of(metadata: Any, job_name: str, job_uid: str) -> bool:
    """Whether a pod (its metadata) is the head pod of the Job ``job_name`` with UID ``job_uid``: its one controlling
    Job is exactly that Job (name and UID both), and the pod has a nonempty name and UID of its own. The comparison
    every caller that knows the expected Job uses: the live selector, the capture, status and terminal access."""
    name, uid = _field(metadata, "name"), _field(metadata, "uid")
    if not isinstance(name, str) or not name or not isinstance(uid, str) or not uid:
        return False
    return controlling_job(_field(metadata, "owner_references")) == (job_name, job_uid)
