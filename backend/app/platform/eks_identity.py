"""Whether a live EKS cluster is the one this installation deployed (pure; no SDK, no database).

The one ARN plus creation-time rule (``same_cluster``) is shared with the endpoint policy. A cluster
deleted and recreated under the same name keeps its ARN, so both are compared. ``verify_cluster``
applies it to observations: quota credit and observed pool settings are associated with the deployment
only when this returns None.

- With the recorded endpoint snapshot (``aws_eks_endpoint_snapshot``): its ARN must be in the configured
  account and region, and match the live ARN and creation time.
- Without one (fresh or legacy installations): the configured name, account and region, plus the endpoint
  and CA recorded from the deployment outputs, must all match the live cluster.
- A malformed snapshot is never replaced by the weaker comparison.
"""

from __future__ import annotations

import json
from datetime import datetime

SNAPSHOT_KEY = "aws_eks_endpoint_snapshot"

_BLANK = frozenset({"", "null", "none"})


def parse_time(value) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def same_instant(a, b) -> bool:
    left, right = parse_time(a), parse_time(b)
    return left is not None and right is not None and abs((left - right).total_seconds()) < 1


def same_cluster(arn: str | None, created_at, live: dict) -> bool:
    """The live cluster has this ARN and this creation time."""
    return bool(arn) and live.get("arn") == arn and same_instant(live.get("createdAt"), created_at)


def _value(config: dict, key: str) -> str:
    raw = config.get(key)
    text = str(raw).strip() if raw is not None else ""
    return "" if text.lower() in _BLANK else text


def _arn_scope(arn: str) -> tuple[str, str] | None:
    """(region, account) of an EKS cluster ARN, or None when it is not one."""
    parts = (arn or "").split(":")
    if len(parts) < 6 or parts[0] != "arn" or parts[2] != "eks":
        return None
    return parts[3], parts[4]


def _scope_mismatch(arn: str, region: str, account: str) -> str | None:
    scope = _arn_scope(arn)
    if scope is None:
        return "identity_unrecorded"
    if region and scope[0] != region:
        return "region_mismatch"
    if account and scope[1] != account:
        return "account_mismatch"
    return None


def _snapshot(config: dict) -> dict | None | str:
    """The recorded snapshot; None when absent; ``"invalid"`` when present but unusable."""
    raw = config.get(SNAPSHOT_KEY)
    if raw is None or (isinstance(raw, str) and raw.strip().lower() in _BLANK):
        return None
    try:
        snapshot = raw if isinstance(raw, dict) else json.loads(raw)
    except (TypeError, ValueError):
        return "invalid"
    if not isinstance(snapshot, dict) or not snapshot.get("cluster_arn") or not parse_time(snapshot.get("created_at")):
        return "invalid"
    return snapshot


def verify_cluster(config: dict, live: dict, *, caller_account: str | None = None) -> str | None:
    """None when ``live`` is this installation's cluster; otherwise a stable mismatch category.

    ``caller_account`` (the credentials' own account) stands in for the configured account only when
    none is configured.
    """
    region = _value(config, "aws_region")
    account = _value(config, "aws_account_id") or (caller_account or "")
    snapshot = _snapshot(config)
    if snapshot == "invalid":
        return "snapshot_invalid"
    if isinstance(snapshot, dict):
        mismatch = _scope_mismatch(snapshot["cluster_arn"], region, account)
        if mismatch:
            return mismatch
        if not same_cluster(snapshot["cluster_arn"], snapshot["created_at"], live):
            return "cluster_replaced"
        return None

    name = _value(config, "gke_cluster_name")
    endpoint = _value(config, "gke_cluster_endpoint")
    ca = _value(config, "gke_cluster_ca_cert")
    if not (name and endpoint and ca and region and account):
        return "identity_unrecorded"
    if live.get("name") != name:
        return "name_mismatch"
    mismatch = _scope_mismatch(str(live.get("arn") or ""), region, account)
    if mismatch:
        return mismatch
    live_ca = ((live.get("certificateAuthority") or {}).get("data") or "").strip()
    if (live.get("endpoint") or "").rstrip("/") != endpoint.rstrip("/") or live_ca != ca:
        return "endpoint_mismatch"
    return None
