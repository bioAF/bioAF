"""The declared ``NotebookProvider`` operations, with the interface's own defaults, for ad hoc test fakes.

Application code calls the declared contract directly (no method discovery). A test fake that models only
part of a backend inherits this, so it answers every declared operation exactly as the interface default
does unless it overrides one (its own methods and a ``manages_workloads = True`` class attribute win).
"""

from __future__ import annotations

from app.adapters.base import NotebookProvider


class NotebookContract:
    manages_workloads = False  # the interface default (``NotebookProvider.manages_workloads``)
    reserve_workload = NotebookProvider.reserve_workload
    resolve_workload = NotebookProvider.resolve_workload
    recorded_workload = NotebookProvider.recorded_workload
    workload_cluster = NotebookProvider.workload_cluster
    read_owned_identity = NotebookProvider.read_owned_identity

    async def workload_cluster_instance(self):
        """A fake that manages workloads models the cluster its seeded records are bound to
        (``notebook_identity.INSTANCE``); one that manages none has no instance, as the interface says."""
        from tests.support.notebook_identity import INSTANCE

        return INSTANCE if self.manages_workloads is True else None
