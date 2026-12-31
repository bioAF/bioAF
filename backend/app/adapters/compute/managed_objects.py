"""The one owner of bioAF's in-cluster objects: the Cluster Autoscaler's and the workload log collector's.

``reconcile_managed`` takes one component's objects (each its desired manifest and the read, create and patch calls
of one bound cluster handle) and brings them to the desired state:

1. Every object is read before anything is written. One that exists without the component's ownership labels stops
   the pass with nothing written (a name, or an HTTP 409 on create, grants no authority).
2. An object is written only when it is missing or its actual managed fields differ from the desired ones (every
   field the manifest sets, compared with what the cluster holds, not a revision annotation alone), so a second
   healthy pass writes nothing.
3. A patch names the resourceVersion that was read: an object replaced or changed since is refused by the API
   server (409) and never overwritten; a create that finds the object already there is refused too. When only the
   version moved (a controller's status write; the content read is unchanged), the patch is rebuilt from a fresh
   read and retried, at most ``PATCH_ATTEMPTS`` times.
4. Every object is read back afterwards and must be owned and carry the desired fields; one the cluster did not
   keep (a mutating webhook, a concurrent writer) fails the pass.
5. Fields the manifest owns for routing and security (``EXACT``: where pods may run and as whom, what their
   containers may do, a collector's configuration, RBAC rules and bindings, admission validations) must equal the
   desired value exactly: anything added there is drift and the patch removes it. Elsewhere a field the cluster
   adds (a server default) is allowed (review round 2, finding 7).
6. A workload's pod template carries its inputs' revision (``ManagedObject.restart_for``: its ConfigMap, the
   identity on its service account): a digest of their UIDs and resource versions as the cluster holds them, part
   of the workload's desired state on every pass. A repaired input changes it, so the pods restart and load the
   input; a pass that saw no reply, a dropped annotation or a restart that never happened is put right by the next
   pass; a pass that only changed RBAC, or nothing, restarts nothing.

Blocking (run off the loop). Provider exceptions other than the conflicts above propagate unchanged.
"""

from __future__ import annotations

import copy
import functools
import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from kubernetes import client
from kubernetes.client.rest import ApiException


class ManagedObjectOwnership(Exception):
    """A same-named object exists without the component's ownership labels."""

    def __init__(self, kind: str) -> None:
        super().__init__(f"A {kind} with bioAF's name exists that bioAF does not manage.")
        self.kind = kind


class ManagedObjectConflict(Exception):
    """The object changed during the pass (replaced, created by someone else, or not kept as written)."""

    def __init__(self, kind: str) -> None:
        super().__init__(f"The {kind} changed while bioAF was reconciling it.")
        self.kind = kind


@dataclass(frozen=True)
class ManagedObject:
    kind: str
    desired: dict
    read: Callable[[], Any]
    create: Callable[[dict], Any]
    patch: Callable[[dict], Any]
    # The kinds of this pass's objects whose repair restarts this workload's pods (rule 6).
    restart_for: frozenset[str] = frozenset()


PATCH_ATTEMPTS = 3

# Fields a status writer or the API server changes without changing what bioAF read.
_VOLATILE_METADATA = ("resourceVersion", "managedFields")


def _content(obj: dict) -> dict:
    body = {k: v for k, v in obj.items() if k != "status"}
    body["metadata"] = {k: v for k, v in (obj.get("metadata") or {}).items() if k not in _VOLATILE_METADATA}
    return body


def _guarded(obj: "ManagedObject", read: dict, body_for: Callable[[dict], dict], owned: Callable[[dict], bool]) -> None:
    """Patch ``obj`` from what was read; on a conflict retry only while the object is still bioAF's and its
    content read is unchanged (a version-only change), never once it was replaced or changed by someone else."""
    current = read
    for _attempt in range(PATCH_ATTEMPTS):
        # Ownership and content are checked right before every write, not only at the start of the pass.
        fresh = _read(obj)
        if fresh is None or not owned(fresh) or _content(fresh) != _content(current):
            raise ManagedObjectConflict(obj.kind)  # replaced or changed by someone else: never overwritten
        current = fresh
        try:
            obj.patch(body_for(current))
            return
        except ApiException as exc:
            if exc.status != 409:
                raise
    raise ManagedObjectConflict(obj.kind)


# The pod-template annotation a restart sets: a digest of the repaired inputs' resource versions.
RESTART_ANNOTATION = "bioaf.io/inputs-repaired"

_POD = ("spec", "template", "spec")
_POD_EXACT: tuple[tuple[str, ...], ...] = tuple(
    _POD + (field,)
    for field in (
        "nodeSelector",
        "tolerations",
        "affinity",
        "serviceAccountName",
        "hostNetwork",
        "hostPID",
        "hostIPC",
        "securityContext",
        "priorityClassName",
    )
) + (_POD + ("containers", "*", "securityContext"),)
# Rule 5: the owned routing and security fields, compared exactly, per kind.
EXACT: dict[str, tuple[tuple[str, ...], ...]] = {
    "ConfigMap": (("data",),),
    "Role": (("rules",),),
    "ClusterRole": (("rules",),),
    "RoleBinding": (("roleRef",), ("subjects",)),
    "ClusterRoleBinding": (("roleRef",), ("subjects",)),
    "DaemonSet": _POD_EXACT,
    "Deployment": _POD_EXACT,
    "ValidatingAdmissionPolicy": (
        ("spec", "validations"),
        ("spec", "matchConditions"),
        ("spec", "failurePolicy"),
        ("spec", "matchConstraints", "namespaceSelector"),
        ("spec", "matchConstraints", "objectSelector"),
        # Exclusions take precedence over inclusions (review round 3, finding 3): both are owned exactly.
        ("spec", "matchConstraints", "resourceRules"),
        ("spec", "matchConstraints", "excludeResourceRules"),
    ),
    "ValidatingAdmissionPolicyBinding": (
        ("spec", "policyName"),
        ("spec", "validationActions"),
        ("spec", "matchResources"),
    ),
}


_SERIALIZER = client.ApiClient


def plain(obj: Any) -> dict:
    """The object as the API's JSON (camelCase keys), whether the client returned a model or a mapping."""
    if isinstance(obj, Mapping):
        return dict(obj)
    return _SERIALIZER().sanitize_for_serialization(obj)


def drifted(actual: Any, desired: Any) -> bool:
    """Whether the actual value lacks any field the desired one sets (maps by key, lists item by item)."""
    if isinstance(desired, Mapping):
        if actual is None and not desired:
            return False
        if not isinstance(actual, Mapping):
            return True
        return any(drifted(actual.get(key), value) for key, value in desired.items())
    if isinstance(desired, list):
        if actual is None and not desired:
            return False
        if not isinstance(actual, list) or len(actual) != len(desired):
            return True
        return any(drifted(a, d) for a, d in zip(actual, desired))
    return actual != desired


def _empty(value: Any) -> bool:
    return value is None or value == {} or value == []


def _normalized(actual: Any, kind: str) -> Any:
    """``actual`` without the API server's known defaults inside owned exact fields: a ServiceAccount subject's
    ``apiGroup: ""`` (found in kind) and an admission rule's ``scope: "*"``. Nothing else is excused; an empty string
    elsewhere is a value."""
    if kind in ("RoleBinding", "ClusterRoleBinding") and isinstance(actual, Mapping):
        subjects = actual.get("subjects")
        if isinstance(subjects, list):
            actual = dict(actual)
            actual["subjects"] = [
                {k: v for k, v in s.items() if not (k == "apiGroup" and v == "" and s.get("kind") == "ServiceAccount")}
                if isinstance(s, Mapping)
                else s
                for s in subjects
            ]
    if kind == "ValidatingAdmissionPolicy" and isinstance(actual, Mapping):
        constraints = (actual.get("spec") or {}).get("matchConstraints")
        if isinstance(constraints, Mapping) and isinstance(constraints.get("resourceRules"), list):
            actual = copy.deepcopy(dict(actual))
            actual["spec"]["matchConstraints"]["resourceRules"] = [
                {k: v for k, v in r.items() if not (k == "scope" and v == "*")} if isinstance(r, Mapping) else r
                for r in constraints["resourceRules"]
            ]
    return actual


def _same(actual: Any, desired: Any) -> bool:
    """Exact equality, with an absent, null, empty map and empty list all meaning "not set"."""
    if _empty(actual) and _empty(desired):
        return True
    if isinstance(desired, Mapping):
        if not isinstance(actual, Mapping):
            return False
        keys = {k for k, v in actual.items() if not _empty(v)} | {k for k, v in desired.items() if not _empty(v)}
        return all(_same(actual.get(k), desired.get(k)) for k in keys)
    if isinstance(desired, list):
        return isinstance(actual, list) and len(actual) == len(desired) and all(map(_same, actual, desired))
    return actual == desired


def _named(actual: Any, desired_item: Any) -> Any:
    """The actual list item a desired one names (containers are merged by name)."""
    name = desired_item.get("name") if isinstance(desired_item, Mapping) else None
    for item in actual if isinstance(actual, list) else []:
        if isinstance(item, Mapping) and item.get("name") == name:
            return item
    return None


def _exact_pairs(actual: Any, desired: dict, kind: str):
    """(actual value, desired value, concrete path in the desired body) for every owned exact field."""
    actual = _normalized(actual, kind)
    for path in EXACT.get(kind, ()):
        if "*" not in path:
            yield _get(actual, path), _get(desired, path), path
            continue
        star = path.index("*")
        head, tail = path[:star], path[star + 1 :]
        for i, item in enumerate(_get(desired, head) or []):
            other = _named(_get(actual, head), item)
            yield _get(other, tail), _get(item, tail), head + (i,) + tail


def _get(obj: Any, path) -> Any:
    for step in path:
        if isinstance(step, int):
            obj = obj[step] if isinstance(obj, list) and step < len(obj) else None
        else:
            obj = obj.get(step) if isinstance(obj, Mapping) else None
    return obj


def _with_removals(actual: Any, desired: Any) -> Any:
    """``desired`` plus a null for every map key only ``actual`` has (the patch then removes it)."""
    if not isinstance(actual, Mapping):
        return copy.deepcopy(desired)
    if not isinstance(desired, Mapping):
        return copy.deepcopy(desired)
    body = {k: _with_removals(actual.get(k), v) for k, v in desired.items()}
    for key in actual:
        if key not in desired:
            body[key] = None
    return body


def _patch_body(existing: dict, desired: dict, kind: str) -> dict:
    body = copy.deepcopy(desired)
    for actual, wanted, path in _exact_pairs(existing, desired, kind):
        if _same(actual, wanted):
            continue
        target = body
        for step in path[:-1]:
            target = target[step] if isinstance(step, int) else target.setdefault(step, {})
        target[path[-1]] = _with_removals(actual, wanted) if wanted is not None else None
    body["metadata"]["resourceVersion"] = (existing.get("metadata") or {}).get("resourceVersion")
    return body


def out_of_date(actual: Any, desired: dict, kind: str) -> bool:
    """Whether ``actual`` lacks a field the manifest sets (rule 2) or differs in an owned exact field (rule 5)."""
    return drifted(actual, desired) or any(not _same(a, d) for a, d, _ in _exact_pairs(actual, desired, kind))


def owned_by(labels: Mapping[str, str]) -> Callable[[dict], bool]:
    """The ownership rule: the object carries every one of ``labels``."""

    def owned(obj: dict) -> bool:
        present = (obj.get("metadata") or {}).get("labels") or {}
        return all(present.get(key) == value for key, value in labels.items())

    return owned


def _read(obj: ManagedObject) -> dict | None:
    try:
        return plain(obj.read())
    except ApiException as exc:
        if exc.status == 404:
            return None
        raise


def refuse_foreign(objects: list[ManagedObject], *, owned: Callable[[dict], bool]) -> None:
    """Rule 1 alone, for a component reconciled in phases: read every object and refuse one bioAF does not own,
    before any phase writes."""
    for obj in objects:
        existing = _read(obj)
        if existing is not None and not owned(existing):
            raise ManagedObjectOwnership(obj.kind)


def reconcile_managed(objects: list[ManagedObject], *, owned: Callable[[dict], bool]) -> int:
    """Bring ``objects`` to their desired state (module docstring); returns how many writes were made."""
    found = []
    for obj in objects:
        existing = _read(obj)
        if existing is not None and not owned(existing):
            raise ManagedObjectOwnership(obj.kind)
        found.append(existing)
    writes = 0
    effective: list[dict] = []
    for obj, existing in zip(objects, found):
        desired = _with_inputs(obj, objects, owned) if obj.restart_for else obj.desired
        effective.append(desired)
        try:
            if existing is None:
                obj.create(desired)
            elif out_of_date(existing, desired, obj.kind):
                _guarded(obj, existing, functools.partial(_patch_body, desired=desired, kind=obj.kind), owned)
            else:
                continue
        except ApiException as exc:
            if exc.status == 409:
                raise ManagedObjectConflict(obj.kind) from None
            raise
        writes += 1
    for obj, desired in zip(objects, effective):
        now = _read(obj)
        if now is None or not owned(now) or out_of_date(now, desired, obj.kind):
            raise ManagedObjectConflict(obj.kind)
    return writes


def _with_inputs(workload: ManagedObject, objects: list[ManagedObject], owned: Callable[[dict], bool]) -> dict:
    """Rule 6: the workload's desired state with its inputs' revision on the pod template, from the inputs as the
    cluster holds them now (earlier in ``objects``, so already reconciled in this pass). Each input must still be
    bioAF's and as desired before the workload is written from it (review round 3, finding 4): one replaced or changed
    since its reconcile stops the pass before the workload is touched."""
    versions = []
    for obj in objects:
        if obj is workload or obj.kind not in workload.restart_for:
            continue
        now = _read(obj)
        if now is None or not owned(now) or out_of_date(now, obj.desired, obj.kind):
            raise ManagedObjectConflict(obj.kind)
        meta = now.get("metadata") or {}
        versions.append(f"{obj.kind}/{meta.get('name')}={meta.get('uid')}:{meta.get('resourceVersion')}")
    desired = copy.deepcopy(workload.desired)
    template = desired.setdefault("spec", {}).setdefault("template", {}).setdefault("metadata", {})
    template.setdefault("annotations", {})[RESTART_ANNOTATION] = hashlib.sha256(
        "\n".join(sorted(versions)).encode()
    ).hexdigest()[:16]
    return desired
