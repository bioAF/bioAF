"""Runner Kubernetes service accounts and their pod-identity annotations.

The compute, notebook and cellxgene Kubernetes adapters each bind their runner KSA to a cloud
identity through annotations the ``PodIdentityProvider`` supplies (GKE Workload Identity, EKS
IRSA). On the upgrade path the KSA can exist without them, or a pre-existing namespace can lack the
KSA altogether; those mechanics live here once. Resolving the identity stays with each adapter.

On EKS a pod whose account is not bound to its IRSA role runs with the node's instance role, so the
adapters confirm the binding there (``confirm_service_account_annotations``) before creating anything.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

from kubernetes import client
from kubernetes.client.rest import ApiException

logger = logging.getLogger("bioaf.adapters.kubernetes.service_account")

_BLANK = frozenset({"", "null", "none"})


class ServiceAccountBindingError(RuntimeError):
    """A runner service account could not be bound to its intended cloud identity, so nothing was created.

    ``reason`` is one of ``missing_identity``, ``conflicting_identity``, ``unreadable`` or ``mismatch``.
    The message is safe to show: it names the account and namespace, never a credential.
    """

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def on_eks() -> bool:
    """Whether this installation's managed cluster is EKS (the cloud-resolved cluster backend)."""
    from app.platform.cloud_provider import backend_for

    return backend_for("cluster_auth") == "eks"


def recorded_identity(candidates: Iterable[str | None], *, workload: str) -> str:
    """The one identity the recorded settings agree on ("" when none is recorded).

    AWS records each runner role under the shared ``*_runner_sa_email`` key and an ARN mirror. Both are
    kept; when they disagree, neither is chosen.
    """
    values = {value.strip() for value in candidates if value and value.strip().lower() not in _BLANK}
    if len(values) > 1:
        raise ServiceAccountBindingError(
            "conflicting_identity",
            f"The deployment records more than one {workload} runner role, so the {workload} was not started. "
            "Re-run the compute deployment to restore a single runner role.",
        )
    return next(iter(values), "")


def ensure_service_account(core_v1, *, namespace: str, service_account: str, annotations: dict) -> None:
    """Create ``service_account`` in ``namespace`` when it is missing (a namespace created by an older release).

    Best effort, like the annotation patch: an existing account is left as it is (its annotations are
    reconciled separately), and a failed read or create is logged. EKS callers then confirm the binding.
    """
    try:
        core_v1.read_namespaced_service_account(name=service_account, namespace=namespace)
        return
    except ApiException as exc:
        if exc.status != 404:
            logger.warning(
                "Could not read service account %s in %s (status=%s)", service_account, namespace, exc.status
            )
            return
    except Exception as exc:
        logger.warning(
            "Could not read service account %s in %s (error_type=%s)", service_account, namespace, type(exc).__name__
        )
        return
    try:
        core_v1.create_namespaced_service_account(
            namespace=namespace,
            body=client.V1ServiceAccount(
                metadata=client.V1ObjectMeta(
                    name=service_account,
                    labels={"bioaf.io/managed": "true"},
                    annotations=annotations or None,
                )
            ),
        )
    except Exception as exc:
        logger.warning(
            "Could not create service account %s in %s (error_type=%s)", service_account, namespace, type(exc).__name__
        )
        return
    logger.info("Created missing service account %s in %s", service_account, namespace)


def ensure_service_account_annotations(core_v1, *, namespace: str, service_account: str, desired: dict) -> None:
    """Patch ``desired`` onto the service account if any value differs; failures are logged, not raised.

    An empty ``desired`` (no cloud identity configured) does nothing.
    """
    if not desired:
        return
    try:
        sa = core_v1.read_namespaced_service_account(name=service_account, namespace=namespace)
        current = sa.metadata.annotations or {}
        if any(current.get(k) != v for k, v in desired.items()):
            core_v1.patch_namespaced_service_account(
                name=service_account,
                namespace=namespace,
                body={"metadata": {"annotations": desired}},
            )
            logger.info("Patched pod-identity annotation on %s", service_account)
    except Exception:
        logger.exception("Failed to patch pod-identity annotation on %s", service_account)


def confirm_service_account_annotations(
    core_v1, *, namespace: str, service_account: str, desired: dict, workload: str
) -> None:
    """Correct a stale or missing binding, then confirm the account carries ``desired``, or raise.

    ``ServiceAccountBindingError`` means the pod would run as some other identity (or none).
    """
    if not desired:
        raise ServiceAccountBindingError(
            "missing_identity",
            f"The {workload} runner role is not configured for this cluster, so the {workload} was not started. "
            "Re-run the compute deployment to restore it.",
        )
    ensure_service_account_annotations(core_v1, namespace=namespace, service_account=service_account, desired=desired)
    try:
        account = core_v1.read_namespaced_service_account(name=service_account, namespace=namespace)
    except Exception as exc:
        raise ServiceAccountBindingError(
            "unreadable",
            f"Could not read the {service_account} service account in {namespace} to confirm its cloud identity, "
            f"so the {workload} was not started.",
        ) from exc
    current = (account.metadata.annotations if account.metadata else None) or {}
    if any(current.get(key) != value for key, value in desired.items()):
        raise ServiceAccountBindingError(
            "mismatch",
            f"The {service_account} service account in {namespace} is not bound to the configured runner role and "
            f"could not be corrected, so the {workload} was not started. Check that the backend may patch service "
            "accounts in that namespace.",
        )


def retire_runner_edit_binding(rbac_v1, *, namespace: str, binding: str, service_account: str) -> None:
    """Remove the ``edit`` RoleBinding older releases granted a runner account whose pods never use it.

    Only exactly that binding goes: the managed label, ``ClusterRole/edit`` and the runner as its only
    subject, deleted under UID and resource-version preconditions. Anything else (an operator's grant,
    an edited binding) is left alone. Best effort: a failure is logged and setup continues.
    """
    try:
        current = rbac_v1.read_namespaced_role_binding(name=binding, namespace=namespace)
    except ApiException as exc:
        if exc.status != 404:
            logger.warning("Could not read role binding %s in %s (status=%s)", binding, namespace, exc.status)
        return
    except Exception as exc:
        logger.warning("Could not read role binding %s in %s (error_type=%s)", binding, namespace, type(exc).__name__)
        return
    meta = current.metadata
    role = current.role_ref
    subjects = list(current.subjects or [])
    ours = (
        (meta.labels or {}).get("bioaf.io/managed") == "true"
        and role is not None
        and role.kind == "ClusterRole"
        and role.name == "edit"
        and len(subjects) == 1
        and subjects[0].kind == "ServiceAccount"
        and subjects[0].name == service_account
        and subjects[0].namespace == namespace
    )
    if not ours:
        logger.info(
            "Leaving role binding %s in %s in place: it is not the runner binding bioAF created", binding, namespace
        )
        return
    try:
        rbac_v1.delete_namespaced_role_binding(
            name=binding,
            namespace=namespace,
            body=client.V1DeleteOptions(
                preconditions=client.V1Preconditions(uid=meta.uid, resource_version=meta.resource_version)
            ),
        )
        logger.info("Removed the unused edit binding %s from %s", binding, namespace)
    except ApiException as exc:
        if exc.status != 404:
            logger.warning("Could not remove role binding %s in %s (status=%s)", binding, namespace, exc.status)
    except Exception as exc:
        logger.warning("Could not remove role binding %s in %s (error_type=%s)", binding, namespace, type(exc).__name__)
