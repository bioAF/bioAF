"""The Google service-account key staged for notebook and viewer Pods: one rule for both adapters.

Each workload gets its own Secret (``stage_workload_key``), created once from the configuration current at its
launch, immutable, carrying the workload's ownership labels, and owned by (deleted with) the workload after it is
created; it is never replaced. A rotation therefore reaches only workloads launched after it: Kubernetes
propagates an updated Secret into running containers, so a shared Secret that a rotation replaces would deliver
the new key to every scientific container already running (the shared ``bioaf-gcs-sa-key`` is no longer
written or mounted by notebooks or viewers).

Staged only when the cluster backend uses the key at all and the deployment is in key mode
(``gcp_credential_source: service_account_key``); in ``vm_default`` mode a stored key is never staged or
mounted. A Secret under the name that is not this workload's (another application's, or another workload's) is
never adopted or mounted.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping
from typing import Any

from kubernetes.client.rest import ApiException

KEY_FIELD = "key.json"
VERSION_ANNOTATION = "bioaf.io/key-version"
MANAGED_LABEL = "bioaf.io/managed"


class KeySecretConflict(RuntimeError):
    """A Secret under the key Secret's name is not bioAF's: nothing is replaced or mounted."""


def key_mode(cfg: Mapping[str, Any]) -> bool:
    """Whether the deployment authenticates with the stored key (else workload identity, nothing staged)."""
    key = cfg.get("gcp_service_account_key") or ""
    return cfg.get("gcp_credential_source") == "service_account_key" and bool(key) and key != "null"


def stage_workload_key(
    core,
    *,
    namespace: str,
    name: str,
    cfg: Mapping[str, Any],
    uses_key: bool,
    labels: Mapping[str, str],
    owned: Callable[[Any], bool],
) -> bool:
    """Create the workload's own key Secret ``name`` holding the configuration's current key; True when it may
    be mounted.

    ``cfg`` must be the configuration read right before staging (``staging_config``). ``labels``: the
    workload's ownership labels; ``owned``: the workload's ownership rule for an object read back. A Secret
    already under the name is adopted only when it is this workload's own (a lost create reply) and bioAF's;
    it is never replaced. Raises ``KeySecretConflict`` otherwise, and lets any other failure propagate.
    """
    if not uses_key or not key_mode(cfg):
        return False
    encoded = base64.b64encode(str(cfg["gcp_service_account_key"]).encode()).decode()
    metadata: dict = {"name": name, "labels": {**labels, MANAGED_LABEL: "true"}}
    version = str(cfg.get("gcp_service_account_key_version") or "")
    if version:
        metadata["annotations"] = {VERSION_ANNOTATION: version}
    body = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": metadata,
        "type": "Opaque",
        "immutable": True,
        "data": {KEY_FIELD: encoded},
    }
    try:
        core.create_namespaced_secret(namespace=namespace, body=body)
        return True
    except Exception as exc:
        create_error = exc
    try:
        existing = core.read_namespaced_secret(name=name, namespace=namespace)
    except ApiException as exc:
        if exc.status == 404:
            raise create_error from None
        raise
    meta = getattr(existing, "metadata", None)
    if ((getattr(meta, "labels", None) or {}).get(MANAGED_LABEL)) != "true" or not owned(existing):
        raise KeySecretConflict(f"the Secret {name} in {namespace} is not this workload's; its key was not staged")
    return True  # this workload's own Secret, created by a create whose reply was lost


async def staging_config(connection, handle, *, uses_key: bool) -> Mapping[str, Any] | None:
    """The configuration a key may be staged from, for notebooks and viewers alike; None: stage nothing.

    A cluster that never uses the key stages nothing. Otherwise the stored settings are re-read for the
    operation's verified cluster (``GkeConnection.current_config``) and staging follows them. When that target
    cannot be verified (no instance on the handle; settings that no longer name it: another cluster, an
    endpoint or CA gone), nothing stale is ever staged: an operation whose cluster was in key mode is refused
    (``ClusterTargetMismatch``), one that was not stages nothing."""
    from app.adapters.kubernetes.connection import ClusterTargetMismatch

    if not uses_key:
        return None
    try:
        return await connection.current_config(handle)
    except ClusterTargetMismatch:
        if key_mode(handle.config):
            raise
        return None
