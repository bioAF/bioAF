"""The Google service-account key Secret staged for notebook and viewer Pods: one rule for both adapters.

Staged only when the cluster backend uses the key at all and the deployment is in key mode
(``gcp_credential_source: service_account_key``); in ``vm_default`` mode a stored key is never staged or
mounted. Written only into a Secret bioAF owns (``bioaf.io/managed``): another application's Secret under the
name is never replaced or mounted. Never backwards: the Secret records the key's version
(``gcp_service_account_key_version``, set when the key is saved), and a launch whose configuration predates a
rotation leaves the newer key in place. A replacement is made over the version read (``resourceVersion``).
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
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


def stage_gcp_key(core, *, namespace: str, name: str, cfg: Mapping[str, Any], uses_key: bool) -> bool:
    """Make the key Secret ``name`` hold the configuration's current key; True when it may be mounted.

    ``cfg`` must be the configuration read right before staging (the adapters re-read it: a mode or key
    changed after the operation acquired its cluster is the one that counts).

    ``uses_key``: the cluster backend reads the key at all (GKE; never EKS). Raises ``KeySecretConflict`` for
    another application's Secret under the name, and lets any other read failure propagate (unknown is not
    absent).
    """
    if not uses_key or not key_mode(cfg):
        return False
    encoded = base64.b64encode(str(cfg["gcp_service_account_key"]).encode()).decode()
    version = str(cfg.get("gcp_service_account_key_version") or "")
    try:
        existing = core.read_namespaced_secret(name=name, namespace=namespace)
    except ApiException as exc:
        if exc.status != 404:
            raise
        existing = None
    metadata: dict = {"name": name, "labels": {MANAGED_LABEL: "true"}}
    if version:
        metadata["annotations"] = {VERSION_ANNOTATION: version}
    body = {"apiVersion": "v1", "kind": "Secret", "metadata": metadata, "type": "Opaque", "data": {KEY_FIELD: encoded}}
    if existing is None:
        core.create_namespaced_secret(namespace=namespace, body=body)
        return True
    meta = getattr(existing, "metadata", None)
    if ((getattr(meta, "labels", None) or {}).get(MANAGED_LABEL)) != "true":
        raise KeySecretConflict(f"the Secret {name} in {namespace} is not bioAF's; its key was not staged")
    stored_version = str(((getattr(meta, "annotations", None) or {}).get(VERSION_ANNOTATION)) or "")
    if stored_version and (not version or version <= stored_version):
        return True  # the Secret already holds a key at least as new as this launch's: never replaced backwards
    if ((getattr(existing, "data", None) or {}).get(KEY_FIELD)) == encoded and (
        not version or version == stored_version
    ):
        return True
    # A newer key, or the same key under a newer version (A, B, A): the recorded version always advances, so a
    # launch carrying an intermediate key can never restore it.
    resource_version = getattr(meta, "resource_version", None)
    if resource_version:
        metadata["resourceVersion"] = resource_version
    core.replace_namespaced_secret(name=name, namespace=namespace, body=body)
    return True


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
