"""The one rule for in-cluster components after a deploy or a confirmed infrastructure update.

The compute adapter reconciles each component it manages and returns typed facts
(``ClusterComponentResult``); this module alone decides what they mean for the operation and what the operator
is told. Both callers (``stack_deployment.deploy_stack`` and ``infra_update_service.run_update_check``) use it,
so a deploy, an output-only update, a no-change update and an interrupted retry all converge the same way.

- The Cluster Autoscaler is best effort: a failure is a warning, the deployed cluster stays, and the next deploy,
  update check or pipeline launch retries it.
- The workload log collector is required for the operation to finish: failed, or not configured (its recorded
  prerequisites missing), it leaves the compute baseline pending and the operation failed (``components_incomplete``,
  the same text on deploy and update) so Check for Infrastructure Updates retries it on the deployed cluster.
  Configured with no eligible node yet is complete (delivery is observed only once a head runs); native (GKE) needs
  nothing.

The decision is typed: each note carries its severity, so no caller reads meaning from the wording.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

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
    ClusterComponentFailure.LAUNCH_AUTHORITY: (
        "bioAF's cluster identity is not in the launcher group its access entry grants, so it cannot be the only "
        "launcher of pipeline Jobs and their logs are not collected"
    ),
}
INCOMPLETE_CATEGORY = "components_incomplete"


class Severity(str, Enum):
    INFO = "info"
    WARNING = "warning"


@dataclass(frozen=True)
class ComponentNote:
    component: str
    severity: Severity
    text: str


@dataclass(frozen=True)
class ComponentDecision:
    """Whether the components let the operation finish, and what to tell the operator."""

    complete: bool
    notes: list[ComponentNote] = field(default_factory=list)
    incomplete: list[str] = field(default_factory=list)

    @property
    def messages(self) -> list[str]:
        return [note.text for note in self.notes]

    @property
    def warnings(self) -> list[str]:
        return [note.text for note in self.notes if note.severity is Severity.WARNING]

    @property
    def summary(self) -> str:
        """The operator's one line for an incomplete operation (deploy and update alike), or the warnings."""
        return " ".join(self.warnings) or (
            "" if self.complete else "Cluster components are not ready. Run Check for Infrastructure Updates to retry."
        )


def decide(results: list[ClusterComponentResult]) -> ComponentDecision:
    notes: list[ComponentNote] = []
    incomplete: list[str] = []

    def note(component: str, severity: Severity, text: str) -> None:
        notes.append(ComponentNote(component, severity, text))

    for result in results:
        component = result.component
        label = _LABELS[component]
        required = component in _REQUIRED
        if result.state is ClusterComponentState.FAILED:
            reason = (
                _FAILURE_TEXT.get(result.failure, "it could not be reconciled")
                if result.failure
                else ("it could not be reconciled")
            )
            if required:
                incomplete.append(component)
                note(
                    component,
                    Severity.WARNING,
                    f"Warning: {label.lower()} is not ready ({reason}). The cluster is deployed; run Check for "
                    "Infrastructure Updates to retry.",
                )
            else:
                note(
                    component,
                    Severity.WARNING,
                    f"Warning: {label.lower()} install failed ({reason}). The cluster is deployed, but pipelines "
                    "and notebooks cannot scale nodes until it is installed; re-running the compute deploy or "
                    "Check for Infrastructure Updates will retry it (idempotent).",
                )
        elif result.state is ClusterComponentState.NOT_CONFIGURED and required:
            incomplete.append(component)
            note(
                component,
                Severity.WARNING,
                f"Warning: {label.lower()} is not configured (the cluster outputs it needs are not recorded). The "
                "cluster is deployed; run Check for Infrastructure Updates to retry.",
            )
        elif result.state is ClusterComponentState.AWAITING_NODES:
            note(component, Severity.INFO, f"{label} configured; it starts on the first eligible node.")
        elif result.state is ClusterComponentState.CURRENT:
            note(component, Severity.INFO, f"{label} {'installed' if result.changed else 'up to date'}.")
    return ComponentDecision(complete=not incomplete, notes=notes, incomplete=incomplete)


async def reconcile() -> ComponentDecision:
    """Reconcile the installation's in-cluster components through the compute adapter and decide."""
    from app.adapters.registry import get_compute_adapter

    return decide(await get_compute_adapter().reconcile_cluster_components())
