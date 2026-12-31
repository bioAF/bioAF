"""EKS's retained container logs: the workload collector's CloudWatch Logs events for a recorded Job's head.

The collector (``app.adapters.compute.log_collector``) writes one stream per head pod, named
``<cluster>.<namespace>.<pod>``, into this installation's workload group; each event's message is a JSON object
with the opaque line and the trusted identity the collector took from Kubernetes (cluster, namespace, pod and its
UID, container, controlling Job and its UID). The query is scoped by the stream prefix of the recorded Job's pods
and a filter on the recorded Job UID; every returned event is then checked against the whole scope, so a stream
or event that does not prove it belongs to the recorded head container makes the read ambiguous rather than
partial. A run without a recorded Job UID is not read here (it keeps its saved copy and pod details).
"""

from __future__ import annotations

import json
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


class EksRetainedLogs(RetainedLogSource):
    def scope(
        self, config: Mapping[str, Any], job_name: str, namespace: str, job_uid: str | None, since: datetime
    ) -> RetainedLogScope | None:
        from app.platform.aws_installation import log_group_name

        account = _configured(config.get("aws_account_id"))
        region = _configured(config.get("aws_region"))
        cluster = _configured(config.get("gke_cluster_name"))
        if not job_uid or not cluster or not log_group_name(account, region, "workload"):
            return None
        return RetainedLogScope(cluster, region, namespace, job_name, job_uid, since)

    async def prepare(self, config: Mapping[str, Any]) -> Any:
        from app.adapters.credentials.aws import AwsCredentialsProvider
        from app.adapters.credentials.base import CredentialAcquisitionError, CredentialFailureCategory

        provider = AwsCredentialsProvider()
        try:
            context = await provider.acquire({"aws_region": _configured(config.get("aws_region"))})
        except CredentialAcquisitionError as exc:
            category = (
                RetainedLogFailure.DENIED
                if exc.category is CredentialFailureCategory.DENIED
                else RetainedLogFailure.UNAVAILABLE
            )
            raise RetainedLogUnavailable(category, exc.exception_type) from None
        return provider, context

    def entries(
        self, config: Mapping[str, Any], scope: RetainedLogScope, page_size: int, context: Any = None
    ) -> Iterator[str | None]:
        from botocore import exceptions as boto

        from app.platform.aws_installation import log_group_name

        provider, credentials = context
        assert scope.job_uid, "scope() never builds an EKS scope without a recorded Job UID"
        group = log_group_name(_configured(config.get("aws_account_id")), scope.location, "workload")
        client = provider.client("logs", scope.location, session=credentials.session)
        prefix = f"{scope.cluster}.{scope.namespace}.{scope.job_name}-"
        request = {
            "logGroupName": group,
            "logStreamNamePrefix": prefix,
            "startTime": int(scope.since.timestamp() * 1000),
            "filterPattern": '{ $.job_uid = "' + scope.job_uid + '" }',
            "limit": page_size,
        }
        events: list[tuple[int, int, str]] = []
        seen: set[str] = set()
        token: str | None = None
        while True:
            try:
                page = client.filter_log_events(**request, **({"nextToken": token} if token else {}))
            except boto.ClientError as exc:
                code = str(exc.response.get("Error", {}).get("Code") or "")
                denied = code in ("AccessDeniedException", "UnrecognizedClientException")
                raise RetainedLogUnavailable(
                    RetainedLogFailure.DENIED if denied else RetainedLogFailure.UNAVAILABLE, code or type(exc).__name__
                ) from None
            except Exception as exc:
                raise RetainedLogUnavailable(RetainedLogFailure.UNAVAILABLE, type(exc).__name__) from None
            for event in page.get("events") or []:
                events.append((int(event.get("timestamp") or 0), len(events), self._verified(event, scope, prefix)))
            token = page.get("nextToken")
            if not token:
                break
            # Continuation is followed through short and empty pages; a token seen before would loop.
            if token in seen:
                raise RetainedLogUnavailable(RetainedLogFailure.INCOMPLETE)
            seen.add(token)
        for _, _, text in sorted(events):
            yield text

    @staticmethod
    def _verified(event: Mapping[str, Any], scope: RetainedLogScope, prefix: str) -> str:
        """The line, once the event proves it is the recorded Job's head container on this cluster."""
        try:
            record = json.loads(event.get("message") or "")
        except ValueError:
            raise RetainedLogUnavailable(RetainedLogFailure.AMBIGUOUS) from None
        stream = str(event.get("logStreamName") or "")
        proven = (
            isinstance(record, dict)
            and stream.startswith(prefix)
            and record.get("cluster") == scope.cluster
            and record.get("namespace") == scope.namespace
            and record.get("container") == scope.container
            and record.get("job") == scope.job_name
            and record.get("job_uid") == scope.job_uid
            and isinstance(record.get("pod"), str)
            and stream == f"{scope.cluster}.{scope.namespace}.{record['pod']}"
            and isinstance(record.get("log"), str)
        )
        if not proven:
            raise RetainedLogUnavailable(RetainedLogFailure.AMBIGUOUS)
        return record["log"]
