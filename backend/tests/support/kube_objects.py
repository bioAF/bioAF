"""A stateful in-memory Kubernetes API double for bioAF's managed in-cluster objects.

Clients are built from method names the way the Kubernetes Python client names them (``read_namespaced_role``,
``create_cluster_role``, ``patch_namespaced_daemon_set``, ...), taking positional or keyword arguments. Objects are
stored as plain dicts by (Kind, namespace, name) with a ``metadata.resourceVersion`` the store advances on every
write; a patch merges maps (a null value removes the key, as a merge patch does) and replaces lists, and is refused with HTTP 409 when its body names a resourceVersion
other than the stored one (the API server's optimistic concurrency). A read returns a copy (``KubeObject``: a dict
that also answers attribute reads such as ``obj.metadata.labels``). Every call is recorded as (verb, Kind, name).

``on_write(verb, kind, name, body)`` runs after a write is stored (a test can change the stored object there, as a
mutating webhook or a concurrent writer would, or raise to model a reply that never arrived). Nothing here talks
to a cluster; the real objects are proved in kind (``tests/integration/kubernetes``).
"""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any, Callable

from kubernetes.client.rest import ApiException

_SNAKE_TO_KIND = {
    "namespace": "Namespace",
    "service_account": "ServiceAccount",
    "config_map": "ConfigMap",
    "role": "Role",
    "role_binding": "RoleBinding",
    "cluster_role": "ClusterRole",
    "cluster_role_binding": "ClusterRoleBinding",
    "daemon_set": "DaemonSet",
    "deployment": "Deployment",
    "job": "Job",
    "pod": "Pod",
    "validating_admission_policy": "ValidatingAdmissionPolicy",
    "validating_admission_policy_binding": "ValidatingAdmissionPolicyBinding",
}
_ARGS = {
    ("read", True): ("name", "namespace"),
    ("read", False): ("name",),
    ("create", True): ("namespace", "body"),
    ("create", False): ("body",),
    ("patch", True): ("name", "namespace", "body"),
    ("patch", False): ("name", "body"),
}


def _camel(key: str) -> str:
    head, *rest = key.split("_")
    return head + "".join(part.title() for part in rest)


class KubeObject(dict):
    """A stored object as the client would return it: dict access, and attribute access in snake_case."""

    status: Any = None

    def __getattr__(self, attr: str) -> Any:
        if attr.startswith("__"):
            raise AttributeError(attr)
        value = self.get(attr, self.get(_camel(attr)))
        return KubeObject(value) if isinstance(value, dict) else value


def _pruned(value: Any) -> Any:
    """A replaced value without its null map entries (a strategic merge removes those keys inside list items too)."""
    if isinstance(value, dict):
        return {k: _pruned(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_pruned(v) for v in value]
    return copy.deepcopy(value)


def _merge(stored: dict, patch: dict) -> dict:
    merged = copy.deepcopy(stored)
    for key, value in patch.items():
        if value is None:
            merged.pop(key, None)
        elif isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = _pruned(value)
    return merged


class KubeObjects:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str | None, str], dict] = {}
        self.calls: list[tuple[str, str, str]] = []
        self.status = SimpleNamespace(
            desired_number_scheduled=0, updated_number_scheduled=0, number_ready=0, observed_generation=None
        )
        self.foreign_daemon_sets: list = []
        self.on_write: Callable[[str, str, str, dict], None] | None = None
        self._version = 0
        # Who the bound handle authenticates as (SelfSubjectReview): bioAF's backend, in the launcher group.
        self.identity_groups = ["bioaf:launchers", "system:authenticated"]
        self.identity_error: Exception | None = None
        # A server-side dry run of a pod, or of a Job by a non-launcher, the admission policy forbids: refused once the
        # policy is enforced for that kind.
        self.policy_enforced = True
        self.jobs_enforced = True

    # --- what a test reads and changes ---------------------------------------------------------------------

    def get(self, kind: str, namespace: str | None, name: str) -> dict:
        return self.objects[(kind, namespace, name)]

    def put(self, kind: str, namespace: str | None, body: dict) -> None:
        """Store an object as someone else wrote it (no call recorded)."""
        body = copy.deepcopy(body)
        body.setdefault("metadata", {})["resourceVersion"] = self._next()
        self.objects[(kind, namespace, body["metadata"]["name"])] = body

    def writes(self) -> list[tuple[str, str, str]]:
        return [c for c in self.calls if c[0] not in ("read", "review", "dry-run")]

    def client(self) -> SimpleNamespace:
        return SimpleNamespace(api=self)

    # --- the API --------------------------------------------------------------------------------------------

    def _next(self) -> str:
        self._version += 1
        return str(self._version)

    def call(self, verb: str, snake: str, namespaced: bool, args: tuple, kwargs: dict) -> Any:
        kind = _SNAKE_TO_KIND[snake]
        values = dict(zip(_ARGS[(verb, namespaced)], args))
        values.update({k: v for k, v in kwargs.items() if not k.startswith("_")})
        namespace = values.get("namespace") if namespaced else None
        body = values.get("body")
        name = values.get("name") or (body or {}).get("metadata", {}).get("name")
        key = (kind, namespace, name)
        if verb == "read":
            self.calls.append(("read", kind, name))
            if key not in self.objects:
                raise ApiException(status=404, reason="Not Found")
            found = KubeObject(copy.deepcopy(self.objects[key]))
            if kind == "DaemonSet":
                # The DaemonSet controller: caught up with every write unless a test pins observed_generation.
                status = copy.copy(self.status)
                if status.observed_generation is None:
                    status.observed_generation = int(found["metadata"].get("generation") or 0)
                found.status = status
            return found
        if verb == "create" and values.get("dry_run") is None and kwargs.get("dry_run"):
            values["dry_run"] = kwargs["dry_run"]
        if verb == "create" and values.get("dry_run"):
            self.calls.append(("dry-run", kind, name or ""))
            if (kind == "Pod" and self.policy_enforced) or (kind == "Job" and self.jobs_enforced):
                exc = ApiException(status=422, reason="Invalid")
                exc.body = (
                    '{"message": "ValidatingAdmissionPolicy \'bioaf-pipeline-head-identity\' with binding '
                    "'bioaf-pipeline-head-identity' denied request: Only the Job controller may create or change a "
                    'pod owned by a Job."}'
                )
                raise exc
            return KubeObject(copy.deepcopy(body))
        self.calls.append((verb, kind, name))
        if verb == "create":
            if key in self.objects:
                raise ApiException(status=409, reason="AlreadyExists")
            stored: dict[str, Any] = copy.deepcopy(body)
            stored.setdefault("metadata", {})["uid"] = f"uid-{kind.lower()}-{self._version + 1}"
        else:
            if key not in self.objects:
                raise ApiException(status=404, reason="Not Found")
            wanted = (body.get("metadata") or {}).get("resourceVersion")
            if wanted is not None and wanted != self.objects[key]["metadata"].get("resourceVersion"):
                raise ApiException(status=409, reason="Conflict")
            stored = _merge(self.objects[key], body)
        stored.setdefault("metadata", {})["resourceVersion"] = self._next()
        stored["metadata"]["generation"] = int(stored["metadata"].get("generation") or 0) + 1
        self.objects[key] = stored
        if self.on_write is not None:
            self.on_write(verb, kind, name, stored)
        return KubeObject(copy.deepcopy(stored))

    def list_daemon_set_for_all_namespaces(self, **_kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(items=list(self.foreign_daemon_sets))

    def create_self_subject_review(self, body: Any = None, **_kwargs: Any) -> SimpleNamespace:
        self.calls.append(("review", "SelfSubjectReview", ""))
        if self.identity_error is not None:
            raise self.identity_error
        user = SimpleNamespace(username="bioaf-backend", groups=list(self.identity_groups))
        return SimpleNamespace(status=SimpleNamespace(user_info=user))


class Api:
    """One API group's client over a shared ``KubeObjects`` store."""

    def __init__(self, store: KubeObjects) -> None:
        self._store = store

    def __getattr__(self, method: str) -> Callable[..., Any]:
        if method in ("list_daemon_set_for_all_namespaces", "create_self_subject_review"):
            return getattr(self._store, method)
        verb, _, rest = method.partition("_")
        if verb not in ("read", "create", "patch"):
            raise AttributeError(method)
        namespaced = rest.startswith("namespaced_")
        snake = rest.removeprefix("namespaced_")
        if snake not in _SNAKE_TO_KIND:
            raise AttributeError(method)

        def call(*args: Any, **kwargs: Any) -> Any:
            return self._store.call(verb, snake, namespaced, args, kwargs)

        return call
