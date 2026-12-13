"""AWS cluster settings: what an EKS installation runs, and the Terraform inputs that keep it so.

Before this step the AWS seam forwarded none of the seven ``k8s_*`` settings, so every existing AWS
cluster runs the compute module's defaults whatever the stored rows say (migrations seeded GCE
names on every installation, and the form saved edits Terraform never received). Forwarding the
rows as they are would silently apply that history on the next upgrade or unrelated plan. Instead:

- a field counts as configured only once an accepted cluster-configuration request supplies it
  (``ADOPTED_KEY``); until then its active value is what the cluster's state runs (the recorded
  ``BASELINE_KEY``), or the module default when nothing is recorded yet;
- ``prepare_run`` resolves every compute plan and apply's inputs from the identified remote state,
  so unconfigured fields carry exactly what is deployed and only configured fields change anything;
- the pipelines disk keeps EKS's own launch template (``disk_size`` on the group) until an operator
  explicitly edits the disk (``DISK_EDIT_KEY``): adopting bioAF's minimal template replaces the
  group, so it never happens as a side effect of an upgrade, sync or other edit.

Provider reads go through ``app.adapters.eks_control_plane``; nothing here changes AWS.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.credentials.blocking import SingleFlightBlocking
from app.platform.eks_identity import SNAPSHOT_KEY
from app.exceptions import UnprocessableError, ValidationError
from app.logging_config import get_app_logger
from app.platform.platform_config_service import PlatformConfigService
from app.services import cluster_settings as cs
from app.services import eks_endpoint
from app.services.cluster_catalog import catalog_for
from app.services.deployment_outputs import identifier_value

logger = get_app_logger(__name__)

ADOPTED_KEY = "aws_cluster_settings_adopted"
BASELINE_KEY = "aws_cluster_settings_baseline"
DISK_EDIT_KEY = "aws_pipeline_disk_edit"
CONFIG_KEYS = (ADOPTED_KEY, BASELINE_KEY, DISK_EDIT_KEY, "compute_deployed", "gke_cluster_name", "aws_region")
RESOLVED_KEY = "_cluster_resolved"

SELECTABLE_DISK_TYPES = ("gp3", "gp2")

FRESH = "fresh"
LEGACY = "legacy"
TEMPLATE = "template"
EXTERNAL = "external"

_CATALOG = catalog_for("aws")
_DEFAULTS = _CATALOG.defaults


def _json(rows: dict, key: str):
    raw = rows.get(key)
    if not raw:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _adopted(rows: dict) -> set[str]:
    value = _json(rows, ADOPTED_KEY)
    return {k for k in value if k in cs.SETTING_KEYS} if isinstance(value, list) else set()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --- active settings (pure) ---------------------------------------------------------------------


def active_settings(rows: dict) -> cs.ActiveClusterSettings:
    adopted = _adopted(rows)
    baseline = _json(rows, BASELINE_KEY) or {}
    values_in_baseline = baseline.get("values")
    recorded: dict = values_in_baseline if isinstance(values_in_baseline, dict) else {}
    deployed = rows.get("compute_deployed") == "true"
    values: dict = {}
    unresolved: list[str] = []
    for key in cs.SETTING_KEYS:
        if key in adopted and rows.get(key) not in (None, ""):
            values[key] = cs.parse_value(key, rows.get(key), _DEFAULTS)
        elif recorded.get(key) is not None:
            values[key] = recorded[key]
        elif key == cs.PIPELINE_DISK_TYPE and deployed:
            # An existing group's disk type is set by EKS's own template: unknown until it is read.
            values[key] = None
            unresolved.append(key)
        else:
            # The compute module's default: what an existing installation runs for a field the old
            # seam never forwarded, and what a fresh installation will get.
            values[key] = getattr(_DEFAULTS, key.removeprefix("k8s_"))
    representation = baseline.get("representation") if deployed else FRESH
    if representation == TEMPLATE:
        disk_change = cs.DISK_CHANGE_RECYCLES_NODES
    elif representation == EXTERNAL:
        disk_change = cs.DISK_CHANGE_UNSUPPORTED
    else:
        disk_change = cs.DISK_CHANGE_REPLACES_POOL
    return cs.ActiveClusterSettings(
        provider="aws",
        settings=cs.ClusterSettings(**{k.removeprefix("k8s_"): v for k, v in values.items()}),
        catalog=_CATALOG,
        unresolved=tuple(unresolved),
        pipeline_disk_change=disk_change,
        extra={"pipeline_disk_representation": representation or LEGACY},
    )


# --- accepting an edit (before any write) --------------------------------------------------------


def normalize_edits(current: cs.ActiveClusterSettings, updates: dict) -> dict:
    """Refuse values EKS cannot run as configured; translate historical GCE names that map exactly."""
    out = dict(updates)
    for key in (cs.PIPELINE_MACHINE, cs.INTERACTIVE_MACHINE):
        if key not in out:
            continue
        name = str(out[key]).strip()
        native = _CATALOG.alias(name) or name
        if _CATALOG.shape(native) is None:
            raise UnprocessableError(
                f"{name} is not a supported EC2 instance type for cluster pools. Choose one of the listed "
                "types or another standard m, r or c family type (GPU, Graviton and burstable types are not "
                "supported for these pools)."
            )
        out[key] = native
    if cs.PIPELINE_DISK_TYPE in out and out[cs.PIPELINE_DISK_TYPE] not in SELECTABLE_DISK_TYPES:
        raise UnprocessableError(
            f"{out[cs.PIPELINE_DISK_TYPE]} is not an EBS volume type bioAF offers for pipeline nodes. Choose gp3 or gp2."
        )
    for key in (cs.PIPELINE_MAX_NODES, cs.INTERACTIVE_MAX_NODES):
        if key in out and int(out[key]) < 1:
            raise UnprocessableError("An EKS node group needs a maximum of at least one node.")
    disk_edit = any(key in out and out[key] != current.settings.value(key) for key in cs.DISK_KEYS)
    if disk_edit and current.pipeline_disk_change == cs.DISK_CHANGE_UNSUPPORTED:
        raise UnprocessableError(
            "The pipeline node group uses a launch template attached outside bioAF, so bioAF cannot change its "
            "disk. Change the disk in that template, or remove it from the group, and retry."
        )
    return out


def edit_rows(rows: dict, current: cs.ActiveClusterSettings, normalized: dict, *, operation_id: int | None) -> dict:
    writes = {key: cs.wire_string(value) for key, value in normalized.items() if key in cs.SETTING_KEYS}
    adopted = sorted(_adopted(rows) | set(writes))
    writes[ADOPTED_KEY] = json.dumps(adopted)
    # An explicit disk edit: a supplied disk field that differs from the active value. An unchanged
    # whole-form echo is not one.
    if any(key in normalized and normalized[key] != current.settings.value(key) for key in cs.DISK_KEYS):
        writes[DISK_EDIT_KEY] = json.dumps(
            {
                "cluster": identifier_value(rows.get("gke_cluster_name")),
                "operation_id": operation_id,
                "accepted_at": _now(),
            }
        )
    return writes


# --- the identified cluster's state -------------------------------------------------------------


@dataclass(frozen=True)
class StatePools:
    cluster_name: str | None
    pipelines: dict | None
    interactive: dict | None
    template: dict | None  # this module's aws_launch_template.pipelines, when in state


def _instance(state: dict, rtype: str, name: str) -> dict | None:
    for resource in (state or {}).get("resources") or []:
        if resource.get("mode") == "managed" and resource.get("type") == rtype and resource.get("name") == name:
            instances = resource.get("instances") or []
            if instances:
                return instances[0].get("attributes") or {}
    return None


def pools_from_state(state: dict | None) -> StatePools:
    cluster = _instance(state or {}, "aws_eks_cluster", "this")
    return StatePools(
        cluster_name=(cluster or {}).get("name"),
        pipelines=_instance(state or {}, "aws_eks_node_group", "pipelines"),
        interactive=_instance(state or {}, "aws_eks_node_group", "interactive"),
        template=_instance(state or {}, "aws_launch_template", "pipelines"),
    )


def _group_template(group: dict | None) -> dict | None:
    templates = (group or {}).get("launch_template") or []
    return templates[0] if templates else None


def representation(pools: StatePools) -> str:
    if pools.pipelines is None:
        return FRESH
    attached = _group_template(pools.pipelines)
    if attached is None:
        return LEGACY
    if pools.template and attached.get("id") == pools.template.get("id"):
        return TEMPLATE
    return EXTERNAL


def _group_values(group: dict | None) -> dict:
    if not group:
        return {}
    scaling = (group.get("scaling_config") or [{}])[0]
    types = group.get("instance_types") or []
    return {
        "machine": types[0] if types else None,
        "max_nodes": scaling.get("max_size"),
        "spot": group.get("capacity_type") == "SPOT" if group.get("capacity_type") else None,
        "disk_size": group.get("disk_size"),
    }


def _template_root(template: dict | None) -> dict:
    """The root volume of this module's template in state, in the module's input shape."""
    for mapping in (template or {}).get("block_device_mappings") or []:
        for ebs in mapping.get("ebs") or []:
            return {
                "device_name": mapping.get("device_name"),
                "volume_size": ebs.get("volume_size"),
                "volume_type": ebs.get("volume_type"),
                "delete_on_termination": ebs.get("delete_on_termination"),
                "encrypted": ebs.get("encrypted"),
                "kms_key_id": ebs.get("kms_key_id"),
            }
    return {}


def _flag(value) -> bool | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        return value
    return str(value).lower() == "true"


def _root_volume_input(root: dict) -> dict:
    """``pipeline_root_volume``: the device, plus deletion and encryption only where set explicitly."""
    out: dict = {"device_name": root.get("device_name") or "/dev/xvda"}
    delete = _flag(root.get("delete_on_termination"))
    if delete is not None:
        out["delete_on_termination"] = delete
    encrypted = _flag(root.get("encrypted"))
    if encrypted is not None:
        out["encrypted"] = encrypted
    if root.get("kms_key_id"):
        out["kms_key_id"] = root["kms_key_id"]
    return out


_METADATA_FIELDS = {
    "HttpEndpoint": "http_endpoint",
    "HttpTokens": "http_tokens",
    "HttpPutResponseHopLimit": "http_put_response_hop_limit",
    "InstanceMetadataTags": "instance_metadata_tags",
}


def _metadata_input(observed: dict | None) -> dict:
    """``pipeline_metadata_options`` from an EC2 MetadataOptions record (the fields it sets)."""
    return {
        name: (observed or {})[key] for key, name in _METADATA_FIELDS.items() if (observed or {}).get(key) is not None
    }


def _template_metadata(template: dict | None) -> dict:
    """This module's template's metadata settings in state, in the module's input shape."""
    blocks = (template or {}).get("metadata_options") or []
    block = blocks[0] if blocks else {}
    return {name: block[name] for name in _METADATA_FIELDS.values() if block.get(name) not in (None, "")}


OBSERVATION_TIMEOUT_SECONDS = 10.0
_disk_type_reads = SingleFlightBlocking("aws-legacy-disk-type-read")

# What the read-only disk-type observation identifies the cluster by (app/platform/eks_identity.py).
OBSERVATION_KEYS = (
    "gke_cluster_name",
    "aws_region",
    "aws_account_id",
    "gke_cluster_endpoint",
    "gke_cluster_ca_cert",
    SNAPSHOT_KEY,
)


async def observed_pipeline_disk_type(rows: dict) -> str | None:
    """The legacy pipelines group's root volume type, read-only, when the group is this installation's (by
    the recorded cluster identity) and launches from exactly one launch configuration; else None.

    For pricing a quota preflight only: nothing is recorded, and the setting stays unresolved until the
    compute plan identifies it from state.
    """
    from app.adapters.eks_control_plane import aws
    from app.platform.eks_identity import verify_cluster

    cluster = identifier_value(rows.get("gke_cluster_name"))
    region = identifier_value(rows.get("aws_region")) or None
    if not cluster:
        return None

    def read() -> dict | None:
        live = aws.describe_cluster(cluster, region)
        mismatch = verify_cluster(rows, live)
        if mismatch:
            logger.info("Legacy pipeline disk type not read: cluster identity %s", mismatch)
            return None
        return aws.node_group_root_volume(cluster, "bioaf-pipelines", region)

    try:
        # Bounded wait; repeated polls join the read in flight rather than starting more threads.
        root = await _disk_type_reads.run(
            (cluster, region, rows.get(SNAPSHOT_KEY)), read, timeout=OBSERVATION_TIMEOUT_SECONDS
        )
    except Exception as exc:
        logger.info("Legacy pipeline disk type not read (error_type=%s)", type(exc).__name__)
        return None
    if root is None or root.get("auto_scaling_groups") != 1:
        return None
    volume_type = root.get("volume_type")
    return volume_type if volume_type in SELECTABLE_DISK_TYPES else None


async def _observed_root_volume(cluster: str, region: str | None) -> dict:
    """The legacy group's root volume as EKS's own launch template (the exact version its Auto Scaling
    group uses) and, where that leaves the type to the AMI, the AMI define it. Raises when unreadable."""
    from app.adapters.eks_control_plane import aws

    return await asyncio.to_thread(aws.node_group_root_volume, cluster, "bioaf-pipelines", region)


def _setting(key: str, adopted: set[str], rows: dict, state_value):
    if key in adopted and rows.get(key) not in (None, ""):
        return cs.parse_value(key, rows.get(key), _DEFAULTS)
    if state_value is not None:
        return state_value
    return getattr(_DEFAULTS, key.removeprefix("k8s_"))


async def prepare_run(
    session: AsyncSession,
    config: dict,
    *,
    phase: str,
    run_id: int | None,
    pull_state: Callable[[], Awaitable[dict | None]],
) -> dict:
    """Resolve the cluster-setting inputs of a compute plan or apply from the identified state."""
    config = dict(config)
    state = await pull_state()
    if state is None:
        raise ValidationError(
            "The remote compute state could not be read, so the cluster's node groups cannot be identified. "
            "Nothing was changed; check the state bucket and retry."
        )
    pools = pools_from_state(state)
    rep = representation(pools)
    adopted = _adopted(config)
    pipelines = _group_values(pools.pipelines)
    interactive = _group_values(pools.interactive)
    region = config.get("aws_region")
    # What this cluster's groups ran when last recorded: the fallback for a group missing from the
    # state while the cluster is still there (an apply interrupted part way through a replacement),
    # so it is recreated as it was rather than with module defaults.
    baseline = _json(config, BASELINE_KEY) or {}
    recorded = (
        (baseline.get("values") or {}) if pools.cluster_name and baseline.get("cluster") == pools.cluster_name else {}
    )

    def _observed(group: dict, field: str, key: str):
        value = group.get(field)
        return value if value is not None else recorded.get(key)

    tfvars: dict = {
        "pipeline_instance_type": _setting(
            cs.PIPELINE_MACHINE, adopted, config, _observed(pipelines, "machine", cs.PIPELINE_MACHINE)
        ),
        "pipeline_max_nodes": _setting(
            cs.PIPELINE_MAX_NODES, adopted, config, _observed(pipelines, "max_nodes", cs.PIPELINE_MAX_NODES)
        ),
        "pipeline_use_spot": _setting(
            cs.PIPELINE_SPOT, adopted, config, _observed(pipelines, "spot", cs.PIPELINE_SPOT)
        ),
        "interactive_instance_type": _setting(
            cs.INTERACTIVE_MACHINE, adopted, config, _observed(interactive, "machine", cs.INTERACTIVE_MACHINE)
        ),
        "interactive_max_nodes": _setting(
            cs.INTERACTIVE_MAX_NODES, adopted, config, _observed(interactive, "max_nodes", cs.INTERACTIVE_MAX_NODES)
        ),
    }
    observed_type: str | None = None
    observed_root: dict | None = None
    observed_metadata: dict | None = None

    if rep == FRESH and recorded and baseline.get("representation") == LEGACY and not _disk_edit_pending(config, pools):
        # A legacy group lost part way through a machine or Spot replacement: recreate it as it was.
        # Only an explicit disk edit adopts the template (which also needs EKS's template launch
        # permission an installation may not have reconciled yet).
        tfvars["pipeline_launch_template"] = False
        tfvars["pipeline_disk_size_gb"] = recorded.get(cs.PIPELINE_DISK_SIZE) or _DEFAULTS.pipeline_disk_size_gb
    elif rep == FRESH:
        recorded_type = recorded.get(cs.PIPELINE_DISK_TYPE)
        tfvars["pipeline_launch_template"] = True
        tfvars["pipeline_disk_size_gb"] = _setting(
            cs.PIPELINE_DISK_SIZE, adopted, config, recorded.get(cs.PIPELINE_DISK_SIZE)
        )
        tfvars["pipeline_disk_type"] = _setting(
            cs.PIPELINE_DISK_TYPE, adopted, config, recorded_type if recorded_type in SELECTABLE_DISK_TYPES else None
        )
        if recorded and isinstance(baseline.get("root_volume"), dict):
            tfvars["pipeline_root_volume"] = baseline["root_volume"]
        if recorded and isinstance(baseline.get("metadata_options"), dict) and baseline["metadata_options"]:
            tfvars["pipeline_metadata_options"] = baseline["metadata_options"]
    elif rep == TEMPLATE:
        root = _template_root(pools.template)
        tfvars["pipeline_launch_template"] = True
        tfvars["pipeline_disk_size_gb"] = _setting(cs.PIPELINE_DISK_SIZE, adopted, config, root.get("volume_size"))
        tfvars["pipeline_disk_type"] = _setting(cs.PIPELINE_DISK_TYPE, adopted, config, root.get("volume_type"))
        tfvars["pipeline_root_volume"] = _root_volume_input(root)
        observed_type = root.get("volume_type")
        observed_root = tfvars["pipeline_root_volume"]
        metadata = _template_metadata(pools.template)
        if metadata:
            tfvars["pipeline_metadata_options"] = metadata
        observed_metadata = metadata or None
    elif rep == EXTERNAL:
        attached = _group_template(pools.pipelines) or {}
        if _disk_edit_pending(config, pools):
            raise ValidationError(
                "The pipeline node group uses a launch template attached outside bioAF, so the requested disk "
                "change cannot be applied. Nothing was changed; change the disk in that template, or remove it "
                "from the group, then retry."
            )
        tfvars["pipeline_launch_template"] = False
        tfvars["pipeline_launch_template_override"] = {
            "id": attached.get("id"),
            "version": str(attached.get("version")),
        }
    else:  # LEGACY
        size_in_state = pipelines.get("disk_size") or _DEFAULTS.pipeline_disk_size_gb
        if _disk_edit_pending(config, pools):
            try:
                observed = await _observed_root_volume(pools.cluster_name or "", region)
            except Exception as exc:
                raise ValidationError(
                    "The backend could not read the pipeline node group's current root volume, which the disk "
                    f"change must preserve ({exc}). Nothing was changed; check the app's EC2 and Auto Scaling "
                    "read access and retry."
                ) from exc
            observed_type = observed.get("volume_type")
            observed_root = _root_volume_input(observed)
            observed_metadata = _metadata_input(observed.get("metadata_options"))
            if cs.PIPELINE_DISK_TYPE in adopted:
                disk_type = _setting(cs.PIPELINE_DISK_TYPE, adopted, config, None)
            elif observed_type in SELECTABLE_DISK_TYPES:
                disk_type = observed_type
            else:
                raise ValidationError(
                    "The pipeline nodes' current disk type "
                    f"({observed_type or 'unknown'}) cannot be kept by bioAF's launch template. Nothing was changed; "
                    "choose gp3 or gp2 as the node disk type with this change."
                )
            tfvars["pipeline_launch_template"] = True
            tfvars["pipeline_disk_size_gb"] = _setting(cs.PIPELINE_DISK_SIZE, adopted, config, size_in_state)
            tfvars["pipeline_disk_type"] = disk_type
            tfvars["pipeline_root_volume"] = _root_volume_input(observed)
            if observed_metadata:
                # Keep the instance metadata settings the group's nodes run with today.
                tfvars["pipeline_metadata_options"] = observed_metadata
        else:
            tfvars["pipeline_launch_template"] = False
            tfvars["pipeline_disk_size_gb"] = size_in_state
            try:
                observed = await _observed_root_volume(pools.cluster_name or "", region)
                observed_type, observed_root = observed.get("volume_type"), _root_volume_input(observed)
                observed_metadata = _metadata_input(observed.get("metadata_options"))
            except Exception as exc:  # a display fact only here: an unrelated plan never depends on it
                logger.info("Pipeline root volume not read for the configuration baseline: %s", exc)

    if phase == "plan":
        await _record_baseline(session, config, pools, rep, observed_type, observed_root, observed_metadata)
    config[RESOLVED_KEY] = tfvars
    return config


def _disk_edit_pending(config: dict, pools: StatePools) -> bool:
    edit = _json(config, DISK_EDIT_KEY)
    if not isinstance(edit, dict):
        return False
    # Tied to the cluster it was accepted for: a later cluster is a fresh group anyway.
    return not edit.get("cluster") or edit.get("cluster") == pools.cluster_name


async def _set(session: AsyncSession, config: dict, key: str, value: str) -> None:
    await PlatformConfigService.set(session, key, value)
    config[key] = value
    await session.flush()


async def _record_baseline(
    session,
    config,
    pools: StatePools,
    rep: str,
    disk_type: str | None,
    root_volume: dict | None,
    metadata_options: dict | None = None,
) -> None:
    """What the identified cluster's state runs, for the configuration view of unconfigured fields."""
    if rep == FRESH:
        # Nothing to record for a group that does not exist yet; a baseline recorded before a group
        # went missing part way through its replacement is what recreates it, so it is kept.
        return
    pipelines = _group_values(pools.pipelines)
    interactive = _group_values(pools.interactive)
    disk_size = pipelines.get("disk_size")
    if rep == TEMPLATE:
        disk_size = _template_root(pools.template).get("volume_size")
    values: dict = {
        cs.PIPELINE_MACHINE: pipelines.get("machine"),
        cs.PIPELINE_MAX_NODES: pipelines.get("max_nodes"),
        cs.PIPELINE_SPOT: pipelines.get("spot"),
        cs.PIPELINE_DISK_SIZE: disk_size,
        cs.PIPELINE_DISK_TYPE: disk_type,
        cs.INTERACTIVE_MACHINE: interactive.get("machine"),
        cs.INTERACTIVE_MAX_NODES: interactive.get("max_nodes"),
    }
    baseline: dict = {"cluster": pools.cluster_name, "representation": rep, "values": values}
    previous = _json(config, BASELINE_KEY) or {}
    same = previous.get("cluster") == baseline["cluster"] and previous.get("representation") == rep
    if same and disk_type is None:
        # An unreadable type does not erase one read earlier for the same cluster's same representation.
        values[cs.PIPELINE_DISK_TYPE] = (previous.get("values") or {}).get(cs.PIPELINE_DISK_TYPE)
    if root_volume is not None:
        baseline["root_volume"] = root_volume
    elif same and previous.get("root_volume"):
        baseline["root_volume"] = previous["root_volume"]
    if metadata_options:
        baseline["metadata_options"] = metadata_options
    elif same and previous.get("metadata_options"):
        baseline["metadata_options"] = previous["metadata_options"]
    if previous != baseline:
        await _set(session, config, BASELINE_KEY, json.dumps(baseline, sort_keys=True))


async def finish_apply(session: AsyncSession, config: dict, *, run_id: int | None, succeeded: bool) -> None:
    """A successful apply ran the resolved inputs: they are now what the cluster runs. A failed or
    interrupted one changes nothing here, so an accepted disk edit is retried by the next plan."""
    resolved = config.get(RESOLVED_KEY)
    if not succeeded or not isinstance(resolved, dict):
        return
    rows = await PlatformConfigService.get_many(session, list(CONFIG_KEYS))
    previous = _json(rows, BASELINE_KEY) or {}
    template = bool(resolved.get("pipeline_launch_template")) or bool(resolved.get("pipeline_launch_template_override"))
    rep = (
        EXTERNAL
        if resolved.get("pipeline_launch_template_override")
        else (TEMPLATE if resolved.get("pipeline_launch_template") else LEGACY)
    )
    values = dict(previous.get("values") or {})
    values.update(
        {
            cs.PIPELINE_MACHINE: resolved.get("pipeline_instance_type"),
            cs.PIPELINE_MAX_NODES: resolved.get("pipeline_max_nodes"),
            cs.PIPELINE_SPOT: resolved.get("pipeline_use_spot"),
            cs.INTERACTIVE_MACHINE: resolved.get("interactive_instance_type"),
            cs.INTERACTIVE_MAX_NODES: resolved.get("interactive_max_nodes"),
        }
    )
    if resolved.get("pipeline_disk_size_gb") is not None and rep != EXTERNAL:
        values[cs.PIPELINE_DISK_SIZE] = resolved["pipeline_disk_size_gb"]
    if template and rep == TEMPLATE:
        values[cs.PIPELINE_DISK_TYPE] = resolved.get("pipeline_disk_type")
    baseline = {
        # After an initial deploy the cluster's name output is stored only later: derive it the way
        # the module names the cluster.
        "cluster": identifier_value(previous.get("cluster"))
        or identifier_value(rows.get("gke_cluster_name"))
        or eks_endpoint.cluster_name(config),
        "representation": rep,
        "values": values,
    }
    root_volume = resolved.get("pipeline_root_volume") or previous.get("root_volume")
    if root_volume:
        baseline["root_volume"] = root_volume
    metadata_options = resolved.get("pipeline_metadata_options") or previous.get("metadata_options")
    if metadata_options:
        baseline["metadata_options"] = metadata_options
    await _set(session, rows, BASELINE_KEY, json.dumps(baseline, sort_keys=True))
    if rows.get(DISK_EDIT_KEY):
        await _set(session, rows, DISK_EDIT_KEY, "")
    logger.info("Recorded the applied AWS cluster settings of run %s", run_id)


async def finish_destroy(session: AsyncSession) -> None:
    """After compute teardown: the destroyed cluster's baseline and pending disk edit no longer apply.
    Configured (adopted) desired settings stay for the next deployment, as on GCP."""
    rows = await PlatformConfigService.get_many(session, list(CONFIG_KEYS))
    for key in (BASELINE_KEY, DISK_EDIT_KEY):
        if rows.get(key):
            await _set(session, rows, key, "")
