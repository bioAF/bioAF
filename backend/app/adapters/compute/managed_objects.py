"""The one owner of bioAF's in-cluster objects: the Cluster Autoscaler's and the workload log collector's.

``reconcile_managed`` takes one component's objects (each its desired manifest and the read, create and patch calls
of one bound cluster handle) and brings them to the desired state:

1. Every object is read before anything is written. One that exists without the component's ownership labels stops
   the pass with nothing written (a name, or an HTTP 409 on create, grants no authority).
2. An object is written only when it is missing or its actual managed fields differ from the desired ones (every
   field the manifest sets, compared with what the cluster holds, not a revision annotation alone), so a second
   healthy pass writes nothing.
3. A patch names the resourceVersion that was read: an object replaced or changed since is refused by the API
   server (409) and never overwritten; a create that finds the object already there is refused too.
4. Every object is read back afterwards and must be owned and carry the desired fields; one the cluster did not
   keep (a mutating webhook, a concurrent writer) fails the pass.

Blocking (run off the loop). Provider exceptions other than the conflicts above propagate unchanged.
"""

from __future__ import annotations

import copy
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


def reconcile_managed(objects: list[ManagedObject], *, owned: Callable[[dict], bool]) -> int:
    """Bring ``objects`` to their desired state (module docstring); returns how many writes were made."""
    found = []
    for obj in objects:
        existing = _read(obj)
        if existing is not None and not owned(existing):
            raise ManagedObjectOwnership(obj.kind)
        found.append(existing)
    writes = 0
    for obj, existing in zip(objects, found):
        try:
            if existing is None:
                obj.create(obj.desired)
            elif drifted(existing, obj.desired):
                body = copy.deepcopy(obj.desired)
                body["metadata"]["resourceVersion"] = (existing.get("metadata") or {}).get("resourceVersion")
                obj.patch(body)
            else:
                continue
        except ApiException as exc:
            if exc.status == 409:
                raise ManagedObjectConflict(obj.kind) from None
            raise
        writes += 1
    for obj in objects:
        now = _read(obj)
        if now is None or not owned(now) or drifted(now, obj.desired):
            raise ManagedObjectConflict(obj.kind)
    return writes
