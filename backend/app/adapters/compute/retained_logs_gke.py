"""GKE's retained container logs: Cloud Logging entries for the head container of a recorded Job."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import datetime
from typing import Any

from app.adapters.compute.retained_logs import (
    RetainedLogFailure,
    RetainedLogScope,
    RetainedLogSource,
    RetainedLogUnavailable,
)


def _configured(value: Any) -> str:
    text = value.strip() if isinstance(value, str) else ""
    return "" if text == "null" else text


class GkeRetainedLogs(RetainedLogSource):
    """Cloud Logging in the recorded project, scoped to this installation's cluster and location."""

    def scope(
        self, config: Mapping[str, Any], job_name: str, namespace: str, job_uid: str | None, since: datetime
    ) -> RetainedLogScope | None:
        # A Job label alone does not tell same-named Jobs in two clusters of one project apart: the query names
        # this installation's cluster and location, and is skipped when the project, cluster or location is unknown.
        if not _configured(config.get("gcp_project_id")):
            return None
        cluster = _configured(config.get("gke_cluster_name"))
        location = _configured(config.get("gke_cluster_location"))
        if not cluster or not location:
            return None
        return RetainedLogScope(cluster, location, namespace, job_name, job_uid, since)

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
        self, config: Mapping[str, Any], scope: RetainedLogScope, page_size: int, context: Any = None
    ) -> Iterator[str | None]:
        import google.cloud.logging

        from app.adapters.compute import kubernetes

        project = _configured(config.get("gcp_project_id"))
        try:
            # The configured identity only: a failed load is unavailable, never retried with default credentials.
            credentials = kubernetes._load_gcp_credentials(dict(config))
            client = google.cloud.logging.Client(project=project, credentials=credentials)
            listed = client.list_entries(
                filter_=self.query(scope),
                order_by="timestamp asc",
                page_size=page_size,
                max_results=kubernetes.CLOUD_LOGGING_MAX_ENTRIES + 1,
            )
            for entry in listed:
                yield self._text(entry.payload)
        except RetainedLogUnavailable:
            raise
        except Exception as exc:
            raise RetainedLogUnavailable(RetainedLogFailure.UNAVAILABLE, type(exc).__name__) from None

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
