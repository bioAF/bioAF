"""GKE's retained container logs: Cloud Logging entries for the head container of a recorded Job.

Mechanics only: the scoped query through the SDK's supported ``Client.list_entries`` (a generator of entries that
fetches its pages as it is consumed; page boundaries are the SDK's own and not visible here), and each entry's line with the identity Cloud Logging recorded with it (the container's resource labels and the pod's
Job labels). The shared reader decides whether every entry proves the recorded launch.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import datetime
from typing import Any

from app.adapters.compute.retained_logs import (
    ReadBudget,
    RecordedLaunch,
    RetainedEntry,
    RetainedLogFailure,
    RetainedLogScope,
    RetainedLogSource,
    RetainedLogUnavailable,
    RetainedReadEnded,
    _PageEnd,
)


class _BoundedSession:
    """The authorized session the SDK client sends through, checked against the read's shared budget before every
    request (each page continuation included) and bounding each request by what remains of it (review round 2:
    the SDK follows continuation inside its generator, where the reader cannot check)."""

    def __init__(self, session: Any, budget: ReadBudget | None) -> None:
        self._session = session
        self._budget = budget

    def request(self, method: str, url: str, *args: Any, **kwargs: Any) -> Any:
        if self._budget is not None:
            remaining = self._budget.remaining()  # raises RetainedReadEnded: no further request
            kwargs["timeout"] = min(remaining, _as_seconds(kwargs.get("timeout"), remaining))
        return self._session.request(method, url, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)


def _as_seconds(timeout: Any, default: float) -> float:
    if isinstance(timeout, (int, float)):
        return float(timeout)
    if isinstance(timeout, tuple) and timeout and all(isinstance(t, (int, float)) for t in timeout):
        return float(max(timeout))
    return default


# The Job controller labels its pods with its UID under one of these names (the older one first).
_UID_LABELS = ("k8s-pod/controller-uid", "k8s-pod/batch_kubernetes_io/controller-uid")


def _configured(value: Any) -> str:
    text = value.strip() if isinstance(value, str) else ""
    return "" if text == "null" else text


class GkeRetainedLogs(RetainedLogSource):
    """Cloud Logging in the recorded project, scoped to this installation's cluster and location."""

    # What Cloud Logging records with every k8s_container entry of a Job's pod. The installation and the pod UID
    # are not recorded there; the query's project, cluster and location bind the installation.
    proves = frozenset({"project", "cluster", "location", "namespace", "container", "job", "job_uid", "pod"})

    def scope(self, config: Mapping[str, Any], launch: RecordedLaunch, since: datetime) -> RetainedLogScope | None:
        # A Job label alone does not tell same-named Jobs in two clusters of one project apart: the query names
        # this installation's cluster and location, and is skipped when the project, cluster or location is unknown.
        project = _configured(config.get("gcp_project_id"))
        if not project:
            return None
        cluster = _configured(config.get("gke_cluster_name"))
        location = _configured(config.get("gke_cluster_location"))
        if not cluster or not location or not launch.consistent:
            return None
        return RetainedLogScope(
            cluster,
            location,
            launch.namespace,
            launch.job_name,
            launch.job_uid,
            since,
            run_id=launch.run_id,
            launch_id=launch.launch_id,
            pod_uid=launch.pod_uid,
            destination=project,
        )

    @staticmethod
    def query(scope: RetainedLogScope) -> str:
        return (
            'resource.type="k8s_container" '
            f'resource.labels.cluster_name="{scope.cluster}" '
            f'resource.labels.location="{scope.location}" '
            f'resource.labels.container_name="{scope.container}" '
            f'resource.labels.namespace_name="{scope.namespace}" '
            f'labels."k8s-pod/job-name"="{scope.job_name}" '
            # A run with a recorded Job UID reads only its own launch's pods (the Job controller labels them with
            # its UID); a run from before UIDs were recorded keeps the name-scoped query (owner decision,
            # 2026-12-14).
            + (
                f'(labels."k8s-pod/controller-uid"="{scope.job_uid}" OR '
                f'labels."k8s-pod/batch_kubernetes_io/controller-uid"="{scope.job_uid}") '
                if scope.job_uid
                else ""
            )
            + f'timestamp>="{scope.since.strftime("%Y-%m-%dT%H:%M:%SZ")}"'
        )

    def entries(
        self,
        config: Mapping[str, Any],
        scope: RetainedLogScope,
        page_size: int,
        context: Any = None,
        budget: ReadBudget | None = None,
    ) -> Iterator[RetainedEntry | _PageEnd]:
        import google.cloud.logging
        from google.auth.transport.requests import AuthorizedSession

        from app.adapters.compute import kubernetes

        project = scope.destination  # bound with the scope, before credentials (review round 2, finding 2)
        try:
            # The configured identity only: a failed load is unavailable, never retried with default credentials.
            credentials = kubernetes._load_gcp_credentials(dict(config))
            client = google.cloud.logging.Client(
                project=project,
                credentials=credentials,
                _use_grpc=False,
                _http=_BoundedSession(AuthorizedSession(credentials), budget),
            )
            listed = client.list_entries(
                filter_=self.query(scope),
                order_by="timestamp asc",
                page_size=page_size,
                max_results=kubernetes.CLOUD_LOGGING_MAX_ENTRIES + 1,
            )
            # Review round 2, finding 1: the supported interface is the generator itself (it has no ``pages``).
            # The SDK follows continuation through short and empty pages; the shared reader checks its deadline
            # and stop signal at every entry and closes the generator once it has its answer.
            for entry in listed:
                yield RetainedEntry(self._text(entry.payload), self._evidence(entry))
        except (RetainedLogUnavailable, RetainedReadEnded):
            raise
        except Exception as exc:
            raise RetainedLogUnavailable(RetainedLogFailure.UNAVAILABLE, type(exc).__name__) from None

    @staticmethod
    def _evidence(entry: Any) -> dict[str, str | None]:
        resource = getattr(getattr(entry, "resource", None), "labels", None)
        resource = resource if isinstance(resource, Mapping) else {}
        labels = getattr(entry, "labels", None)
        labels = labels if isinstance(labels, Mapping) else {}

        def text(value: Any) -> str | None:
            return value if isinstance(value, str) else None

        uids = {labels[key] for key in _UID_LABELS if isinstance(labels.get(key), str) and labels[key]}
        return {
            "project": text(resource.get("project_id")),
            "cluster": text(resource.get("cluster_name")),
            "location": text(resource.get("location")),
            "namespace": text(resource.get("namespace_name")),
            "container": text(resource.get("container_name")),
            "pod": text(resource.get("pod_name")),
            "job": text(labels.get("k8s-pod/job-name")),
            # Both labels, when present, must name one UID.
            "job_uid": next(iter(uids)) if len(uids) == 1 else None,
        }

    @staticmethod
    def _text(payload: Any) -> str | None:
        # One entry per line, without its line ending. A blank line is an entry too (empty, or with no payload at
        # all) and is kept, so the text matches the pod's own log.
        if isinstance(payload, dict):
            return str(payload.get("message", payload))
        if payload is None:
            return ""
        if isinstance(payload, str):
            return payload
        return None
