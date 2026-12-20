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
from dataclasses import dataclass
from typing import Any

from kubernetes.client.rest import ApiException

KEY_FIELD = "key.json"
VERSION_ANNOTATION = "bioaf.io/key-version"
MANAGED_LABEL = "bioaf.io/managed"


class KeySecretConflict(RuntimeError):
    """A Secret under the key Secret's name is not bioAF's: nothing is replaced or mounted."""


@dataclass(frozen=True)
class StagedSecret:
    """The verified identity of a workload's staged key Secret: the object staging created (or adopted after a lost
    create reply). Owner attachment and the workload's record carry this UID; nothing looks it up again."""

    uid: str


def _uid(obj) -> str | None:
    uid = getattr(getattr(obj, "metadata", None), "uid", None)
    return uid if isinstance(uid, str) and uid else None


def key_mode(cfg: Mapping[str, Any]) -> bool:
    """Whether the deployment authenticates with the stored key (else workload identity, nothing staged)."""
    key = cfg.get("gcp_service_account_key") or ""
    return cfg.get("gcp_credential_source") == "service_account_key" and bool(key) and key != "null"


def secret_owned(
    secret,
    *,
    labels_match: Callable[[dict], bool],
    owner_kind: str,
    owner_uid: str | None,
    secret_uid: str | None = None,
    strict: bool = False,
) -> bool:
    """The one ownership rule for a workload's own Secrets (access and key Secrets of notebooks, key Secrets of
    viewers), applied by staging, lost-create adoption, owner attachment and deletion alike.

    bioAF's (``bioaf.io/managed``) and carrying the workload's labels (``labels_match``). With the Secret's own UID
    recorded (``secret_uid``, the identity staging returned), that UID decides: it is exactly the object created,
    whatever its owner references say. Without it, it must be owned by nothing but the workload's recorded object:
    every owner reference is of ``owner_kind`` and names ``owner_uid``. One owned by anything else, or by an object
    whose UID is not recorded, is not this workload's. One without owners and without a recorded UID is proved by
    nothing but its labels: accepted only by discovery (staging, lost-create adoption, owner attachment); with
    ``strict`` (every delete) it is not proven this workload's (never deleted; its UID was never recorded).
    """
    meta = getattr(secret, "metadata", None)
    labels = (getattr(meta, "labels", None) or {}) if meta else {}
    if not isinstance(labels, dict) or labels.get(MANAGED_LABEL) != "true" or not labels_match(labels):
        return False
    if secret_uid:
        return _uid(secret) == secret_uid
    owners = (getattr(meta, "owner_references", None) or []) if meta else []
    for owner in owners:
        if getattr(owner, "kind", None) != owner_kind or not owner_uid or getattr(owner, "uid", None) != owner_uid:
            return False
    return bool(owners) or not strict


def attach_owner(
    core, *, namespace: str, name: str, uid: str, owned: Callable[[Any], bool], owner: Mapping[str, str]
) -> bool:
    """Make ``owner`` (the workload's created object) the owner of the Secret ``uid`` (the identity staging or the
    create returned), so Kubernetes deletes it with that object.

    The Secret is read and must be that very object (``uid``) and pass the workload's rule (``owned``, with
    ``owner``'s UID as the recorded one); the patch carries the UID and the version read as preconditions, so a
    Secret replaced at any point is never attached. True if attached; any failure is left to the release, which
    deletes the Secret under its recorded identity."""
    try:
        existing = core.read_namespaced_secret(name=name, namespace=namespace)
    except Exception:
        return False
    if not uid or _uid(existing) != uid or not owned(existing):
        return False
    version = getattr(getattr(existing, "metadata", None), "resource_version", None)
    metadata: dict = {"uid": uid, "ownerReferences": [dict(owner)]}
    if isinstance(version, str):
        metadata["resourceVersion"] = version
    try:
        core.patch_namespaced_secret(name=name, namespace=namespace, body={"metadata": metadata})
    except Exception:
        return False
    return True


def stage_workload_key(
    core,
    *,
    namespace: str,
    name: str,
    cfg: Mapping[str, Any],
    uses_key: bool,
    labels: Mapping[str, str],
    owned: Callable[[Any], bool],
) -> StagedSecret | None:
    """Create the workload's own key Secret ``name`` holding the configuration's current key; its verified identity
    when it may be mounted (None: nothing staged, mount nothing).

    ``cfg`` must be the configuration read right before staging (``staging_config``). ``labels``: the
    workload's ownership labels; ``owned``: the workload's ownership rule for an object read back. The identity is
    the create's answer; a Secret already under the name is adopted only when it is this workload's own (a lost
    create reply) and bioAF's; it is never replaced. Raises ``KeySecretConflict`` otherwise, and lets any other
    failure propagate (including a Secret whose identity cannot be established: it is never mounted unidentified).
    """
    if not uses_key or not key_mode(cfg):
        return None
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
        created = core.create_namespaced_secret(namespace=namespace, body=body)
    except Exception as exc:
        create_error = exc
    else:
        uid = _uid(created)
        if uid:
            return StagedSecret(uid=uid)
        # An answer without the object's identity: read back, under the same rule as a lost reply.
        create_error = RuntimeError(f"the Secret {name} was created but its identity was not returned")
    try:
        existing = core.read_namespaced_secret(name=name, namespace=namespace)
    except ApiException as exc:
        if exc.status == 404:
            raise create_error from None
        raise
    meta = getattr(existing, "metadata", None)
    if ((getattr(meta, "labels", None) or {}).get(MANAGED_LABEL)) != "true" or not owned(existing):
        raise KeySecretConflict(f"the Secret {name} in {namespace} is not this workload's; its key was not staged")
    uid = _uid(existing)
    if not uid:
        raise create_error
    return StagedSecret(uid=uid)  # this workload's own Secret, created by a create whose reply was lost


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
