"""The one rule for in-cluster components after a deploy or a confirmed infrastructure update.

The compute adapter reconciles each component it manages and returns typed facts
(``ClusterComponentResult``); this module alone decides what they mean for the operation and what the operator
is told. Both callers (``stack_deployment.deploy_stack`` and ``infra_update_service.run_update_check``) use it,
so a deploy, an output-only update, a no-change update and an interrupted retry all converge the same way.

- The Cluster Autoscaler is best effort: a failure is a warning, the deployed cluster stays, and the next deploy,
  update check or pipeline launch retries it.
- The workload log collector is required for the operation to finish: a failure leaves the compute baseline
  pending so Check for Infrastructure Updates retries it. Configured with no eligible node yet is complete
  (delivery is observed only once a head runs).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.adapters.models import ClusterComponentFailure, ClusterComponentResult, ClusterComponentState

_LABELS = {"cluster_autoscaler": "Cluster autoscaler", "workload_log_collector": "Workload log collector"}
_REQUIRED = frozenset({"workload_log_collector"})

_FAILURE_TEXT = {
    ClusterComponentFailure.VERSION: "the cluster's Kubernetes version could not be read or has no pinned release",
    ClusterComponentFailure.OWNERSHIP: "an object with its name exists that bioAF does not manage",
    ClusterComponentFailure.OVERLAP: "another collector already collects the same container output",
    ClusterComponentFailure.DENIED: "the cluster refused the change",
    ClusterComponentFailure.UNAVAILABLE: "the cluster could not be reached",
    ClusterComponentFailure.NOT_READY: "it did not become ready on its nodes in time",
    ClusterComponentFailure.TARGET_CHANGED: "the cluster changed during the operation",
}


@dataclass(frozen=True)
class ComponentDecision:
    """Whether the components let the operation finish, and what to tell the operator."""

    complete: bool
    messages: list[str] = field(default_factory=list)
    incomplete: list[str] = field(default_factory=list)


def decide(results: list[ClusterComponentResult]) -> ComponentDecision:
    messages: list[str] = []
    incomplete: list[str] = []
    for result in results:
        label = _LABELS[result.component]
        if result.state is ClusterComponentState.FAILED:
            reason = (
                _FAILURE_TEXT.get(result.failure, "it could not be reconciled")
                if result.failure
                else ("it could not be reconciled")
            )
            if result.component in _REQUIRED:
                incomplete.append(result.component)
                messages.append(
                    f"Warning: {label.lower()} is not ready ({reason}). The cluster is deployed; run Check for "
                    "Infrastructure Updates to retry."
                )
            else:
                messages.append(
                    f"Warning: {label.lower()} install failed ({reason}). The cluster is deployed, but pipelines "
                    "and notebooks cannot scale nodes until it is installed; re-running the compute deploy or "
                    "Check for Infrastructure Updates will retry it (idempotent)."
                )
        elif result.state is ClusterComponentState.AWAITING_NODES:
            messages.append(f"{label} configured; it starts on the first eligible node.")
        elif result.state is ClusterComponentState.CURRENT:
            messages.append(f"{label} {'installed' if result.changed else 'up to date'}.")
    return ComponentDecision(complete=not incomplete, messages=messages, incomplete=incomplete)


async def reconcile() -> ComponentDecision:
    """Reconcile the installation's in-cluster components through the compute adapter and decide."""
    from app.adapters.registry import get_compute_adapter

    return decide(await get_compute_adapter().reconcile_cluster_components())
