"""Assemble a node-pool quota preflight from live cloud numbers.

`cluster_quota` decides; this fetches what it decides against. Kept separate so
the arithmetic stays pure and testable against the exact figures the pd-balanced
incident produced, while the I/O (cloud quota read, live node count, config
lookup) lives here.

Everything degrades rather than raises. A backend with no quota reader, a service
account without `compute.regions.get`, or an unreachable cluster all produce an
"unverified" verdict, never a blocked operator.
"""

from __future__ import annotations

from dataclasses import replace

from sqlalchemy.ext.asyncio import AsyncSession

from app.logging_config import get_app_logger
from app.adapters.registry import get_compute_adapter
from app.services.cluster_quota import (
    PoolPlan,
    QuotaVerdict,
    evaluate_demand,
)
from app.exceptions import DomainError
from app.services import cluster_settings

logger = get_app_logger(__name__)

# The GKE node pool the pipeline workload runs on. Its name is fixed by the
# compute terraform module.
PIPELINE_POOL_NAME = "bioaf-pipelines"
PIPELINE_DISK_TYPE = cluster_settings.PIPELINE_DISK_TYPE


def _plan_from(config: dict, overrides: dict | None = None, defaults=None) -> PoolPlan:
    """Build a pool shape from the active settings (``k8s_*`` keys), with optional overrides.

    Defaults are the provider's, so an install that never wrote these rows is priced as what its
    pool actually runs, not as zero. A disk type that is not known yet is reported as ``unknown``.
    """
    from app.services.cluster_catalog import catalog_for

    defaults = defaults or catalog_for("gcp").defaults
    merged = {**config, **{k: v for k, v in (overrides or {}).items() if v is not None}}

    def _int(key: str, default: int) -> int:
        try:
            return int(merged.get(key) or default)
        except (TypeError, ValueError):
            return default

    use_spot = merged.get("k8s_pipeline_use_spot")
    if isinstance(use_spot, str):
        use_spot = use_spot == "true"

    disk_type = merged.get("k8s_pipeline_disk_type")
    return PoolPlan(
        machine_type=str(merged.get("k8s_pipeline_machine_type") or defaults.pipeline_machine_type),
        max_nodes=_int("k8s_pipeline_max_nodes", defaults.pipeline_max_nodes),
        disk_size_gb=_int("k8s_pipeline_disk_size_gb", defaults.pipeline_disk_size_gb),
        disk_type=str(disk_type)
        if disk_type
        else ("unknown" if "k8s_pipeline_disk_type" in merged else defaults.pipeline_disk_type),
        use_spot=bool(use_spot if use_spot is not None else defaults.pipeline_use_spot),
    )


class ClusterQuotaService:
    """Preflight a pipeline-pool config against the region's live quota."""

    @staticmethod
    async def evaluate_pipeline_pool(
        session: AsyncSession,
        proposed: dict | None = None,
    ) -> QuotaVerdict:
        """Verdict for the pipeline pool, optionally under a proposed change.

        With `proposed` omitted this reports what the CURRENT pool can build,
        which is what the Components page shows: terraform reporting success and
        GKE reporting RUNNING were both true of a pool that could not create an
        instance, and this is the number that tells them apart.
        """
        active = await cluster_settings.active(session)
        config = active.settings.wire()
        proposed = await ClusterQuotaService._native(session, proposed)
        catalog = active.catalog
        plan = _plan_from(config, proposed, catalog.defaults)

        try:
            adapter = get_compute_adapter()
        except Exception as exc:
            logger.debug("No compute adapter for quota preflight: %s", exc)
            return evaluate_demand(catalog.quota_demand(plan, {}), plan.max_nodes, None)

        # A pool whose disk type the settings leave unresolved is priced at the type it launches with, read in
        # the same bounded, identity-checked quota read (never recorded here).
        resolve_disk = PIPELINE_DISK_TYPE in active.unresolved and not (proposed or {}).get(PIPELINE_DISK_TYPE)
        quotas = None
        try:
            if resolve_disk:
                quotas = await adapter.get_regional_quotas(pool=PIPELINE_POOL_NAME, resolve_pool_disk_type=True)
            else:
                quotas = await adapter.get_regional_quotas(pool=PIPELINE_POOL_NAME)
        except Exception as exc:
            # The adapter is contracted to swallow its own failures; this is the
            # belt-and-braces path for a backend that does not honour that.
            logger.debug("Quota preflight could not read the cloud: %s", exc)
            quotas = None

        observed = getattr(quotas, "pool_disk_type", None) if resolve_disk else None
        if observed in catalog.disk_type_values():
            plan = replace(plan, disk_type=observed)

        try:
            current_usage = await ClusterQuotaService._pool_credit(adapter, quotas, config, catalog)
        except Exception as exc:
            # Same belt-and-braces: without the pool's own consumption the headroom is not known.
            logger.debug("Quota preflight could not measure the pool's own usage: %s", exc)
            quotas, current_usage = None, {}
        return evaluate_demand(catalog.quota_demand(plan, quotas or {}), plan.max_nodes, quotas, current_usage)

    @staticmethod
    async def _pool_credit(adapter, quotas, config: dict, catalog) -> dict[str, float]:
        """What the pipeline pool already holds, by quota key, netted out of its own headroom.

        A reader that attributes the pool's actual resources (AWS) reports it on each quota; that is the
        credit. Otherwise (GCP) the pool's live node count is priced at its EXISTING shape, not the
        proposed one: those are the nodes currently drawing on the quota. Netting them out is what stops
        an operator being blocked by their own running pool.
        """
        if not quotas:
            return {}
        attributed = {name: q.pool_usage for name, q in quotas.items() if q.pool_usage is not None}
        if attributed:
            return attributed
        node_count = await adapter.count_pool_nodes(PIPELINE_POOL_NAME)
        if not node_count:
            return {}
        current = catalog.quota_demand(_plan_from(config, defaults=catalog.defaults), quotas)
        return {metric: cost * node_count for metric, cost in current.per_node.items()}

    @staticmethod
    async def _native(session: AsyncSession, proposed: dict | None) -> dict | None:
        """A proposed edit in the provider's native values; a value it cannot represent is left as
        given (the configure request refuses it; a preflight only prices)."""
        if not proposed:
            return proposed
        try:
            return await cluster_settings.normalize_edits(session, proposed)
        except DomainError:
            return proposed

    @staticmethod
    async def pipeline_pool_demand(session: AsyncSession, proposed: dict | None = None) -> PoolPlan:
        """The pipeline pool's resource demand (active settings, optionally under a proposed edit), in
        the provider's native terms: what a quota reader prices."""
        active = await cluster_settings.active(session)
        return _plan_from(
            active.settings.wire(), await ClusterQuotaService._native(session, proposed), active.catalog.defaults
        )
