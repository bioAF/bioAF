"""The cluster's active configuration: the seven editable pool settings, resolved per provider.

One application contract for both clouds. Callers (the configuration API, quota preflight, notebook
availability, Nextflow sizing, failure messages) ask this module for the active settings and the
catalog behind them; how a provider derives them stays behind its Terraform seam:

- GCP keeps its stored-row semantics: a ``k8s_*`` row is the desired value Terraform receives, with
  the same defaults as always.
- AWS never forwarded these rows before, so a stored row is not evidence of what runs. Its seam
  resolves fields not yet configured under this contract from the cluster's recorded baseline (or
  the module defaults, which is what such an installation runs) and treats the rest as desired.

The ``k8s_*`` keys and their wire meanings are unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.platform_config_service import PlatformConfigService
from app.services.cluster_catalog import ClusterCatalog, ClusterDefaults, MachineShape

PIPELINE_MACHINE = "k8s_pipeline_machine_type"
PIPELINE_MAX_NODES = "k8s_pipeline_max_nodes"
PIPELINE_SPOT = "k8s_pipeline_use_spot"
PIPELINE_DISK_SIZE = "k8s_pipeline_disk_size_gb"
PIPELINE_DISK_TYPE = "k8s_pipeline_disk_type"
INTERACTIVE_MACHINE = "k8s_interactive_machine_type"
INTERACTIVE_MAX_NODES = "k8s_interactive_max_nodes"

SETTING_KEYS = (
    PIPELINE_MACHINE,
    PIPELINE_MAX_NODES,
    PIPELINE_SPOT,
    PIPELINE_DISK_SIZE,
    PIPELINE_DISK_TYPE,
    INTERACTIVE_MACHINE,
    INTERACTIVE_MAX_NODES,
)
DISK_KEYS = (PIPELINE_DISK_SIZE, PIPELINE_DISK_TYPE)

# What changing the pipeline disk does to the pool on this installation.
DISK_CHANGE_REPLACES_POOL = "replace_pool"  # the pool (node group) is recreated
DISK_CHANGE_RECYCLES_NODES = "recycle_nodes"  # the pool stays; its nodes are replaced with new ones
DISK_CHANGE_UNSUPPORTED = "unsupported"  # the pool's disk is managed outside bioAF


@dataclass(frozen=True)
class ClusterSettings:
    pipeline_machine_type: str
    pipeline_max_nodes: int
    pipeline_use_spot: bool
    pipeline_disk_size_gb: int
    # None: an existing pool whose disk type has not been read yet.
    pipeline_disk_type: str | None
    interactive_machine_type: str
    interactive_max_nodes: int

    def value(self, key: str):
        return getattr(self, key.removeprefix("k8s_"))

    def wire(self) -> dict:
        """The settings under their ``k8s_*`` keys, in their API types."""
        return {key: self.value(key) for key in SETTING_KEYS}


@dataclass(frozen=True)
class PoolCapacity:
    """What one node of a pool can grant to a pod; None where the pool's machine is not resolvable."""

    machine_type: str
    cpus: int | None
    memory_gb: int | None
    disk_allocatable_gb: int


@dataclass(frozen=True)
class ActiveClusterSettings:
    provider: str
    settings: ClusterSettings
    catalog: ClusterCatalog
    # k8s_* keys whose actual value is not known yet (reported, never guessed).
    unresolved: tuple[str, ...] = ()
    pipeline_disk_change: str = DISK_CHANGE_REPLACES_POOL
    extra: dict = field(default_factory=dict)

    def pipeline_shape(self) -> MachineShape | None:
        return self.catalog.shape(self.settings.pipeline_machine_type)

    def interactive_shape(self) -> MachineShape | None:
        return self.catalog.shape(self.settings.interactive_machine_type)

    def pipeline_pool_capacity(self) -> PoolCapacity:
        shape = self.pipeline_shape()
        cpus, memory = self.catalog.allocatable(shape) if shape else (None, None)
        return PoolCapacity(
            machine_type=self.settings.pipeline_machine_type,
            cpus=cpus,
            memory_gb=memory,
            disk_allocatable_gb=self.catalog.disk_allocatable_gb(self.settings.pipeline_disk_size_gb),
        )


def _int(value, default: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() == "true"


def _text(value, default: str) -> str:
    text = "" if value is None else str(value).strip()
    return text or default


def parse_value(key: str, value, defaults: ClusterDefaults):
    """One stored ``k8s_*`` row in its API type; the default when it is missing or unreadable."""
    default = getattr(defaults, key.removeprefix("k8s_"))
    if key in (PIPELINE_MAX_NODES, INTERACTIVE_MAX_NODES, PIPELINE_DISK_SIZE):
        return _int(value, default)
    if key == PIPELINE_SPOT:
        return _bool(value, default)
    return _text(value, default)


def settings_from_rows(rows: dict, defaults: ClusterDefaults) -> ClusterSettings:
    """Stored rows over defaults: GCP's long-standing reading of the ``k8s_*`` rows."""
    return ClusterSettings(
        **{key.removeprefix("k8s_"): parse_value(key, rows.get(key), defaults) for key in SETTING_KEYS}
    )


def wire_string(value) -> str:
    """How a setting is stored in platform_config (booleans lowercase, as the API always wrote them)."""
    return str(value).lower() if isinstance(value, bool) else str(value)


def _cloud(provider: str | None):
    from app.services.terraform_cloud import get_terraform_cloud

    return get_terraform_cloud(provider)


def read_keys(provider: str | None) -> tuple[str, ...]:
    """The platform_config keys a provider resolves its active settings from."""
    return tuple(dict.fromkeys((*SETTING_KEYS, *_cloud(provider).cluster_setting_keys())))


def resolve(provider: str | None, rows: dict) -> ActiveClusterSettings:
    """Active settings from already-read rows (pure; for callers that hold a config snapshot)."""
    return _cloud(provider).active_cluster_settings(rows)


async def _provider(session: AsyncSession) -> str:
    from app.platform.cloud_provider import get_cloud_provider

    return await get_cloud_provider(session)


async def active(session: AsyncSession) -> ActiveClusterSettings:
    provider = await _provider(session)
    rows = await PlatformConfigService.get_many(session, list(read_keys(provider)))
    return resolve(provider, rows)


async def observed_pipeline_disk_type(session: AsyncSession) -> str | None:
    """The pipelines pool's disk type read (never written) from its running infrastructure, for an
    installation whose active settings leave it unresolved; None when it cannot be read unambiguously."""
    provider = await _provider(session)
    cloud = _cloud(provider)
    rows = await PlatformConfigService.get_many(session, list(cloud.observation_keys()))
    return await cloud.observed_pipeline_disk_type(rows)


async def normalize_edits(session: AsyncSession, updates: dict) -> dict:
    """Refuse an edit this provider cannot represent, before anything is written; return the edit in
    the provider's native values (an AWS alias becomes its EC2 type)."""
    provider = await _provider(session)
    rows = await PlatformConfigService.get_many(session, list(read_keys(provider)))
    current = resolve(provider, rows)
    return _cloud(provider).normalize_cluster_edits(current, updates)


async def record_edits(session: AsyncSession, updates: dict, *, operation_id: int | None) -> dict:
    """Write an accepted edit's desired rows, plus whatever the provider records about it (on AWS:
    which fields are now configured, and an explicit disk edit). Returns what was written."""
    provider = await _provider(session)
    rows = await PlatformConfigService.get_many(session, list(read_keys(provider)))
    current = resolve(provider, rows)
    cloud = _cloud(provider)
    normalized = cloud.normalize_cluster_edits(current, updates)
    writes = cloud.cluster_edit_rows(rows, current, normalized, operation_id=operation_id)
    for key, value in writes.items():
        await PlatformConfigService.set(session, key, value)
    await session.flush()
    return writes


def job_pool_capacity(current: ActiveClusterSettings):
    """The pipelines pool's capacity in the job spec's terms (the adapter's typed input)."""
    from app.adapters.job_specs import PipelinePoolCapacity

    capacity = current.pipeline_pool_capacity()
    return PipelinePoolCapacity(
        cpus=capacity.cpus, memory_gb=capacity.memory_gb, disk_allocatable_gb=capacity.disk_allocatable_gb
    )


async def pipeline_job_capacity(session: AsyncSession):
    """What a Nextflow task may request on the configured pipelines pool, for this installation."""
    return job_pool_capacity(await active(session))
