"""EKS's retained container logs: the workload collector's CloudWatch Logs events for a recorded Job's head.

The collector (``app.adapters.compute.log_collector``) writes one stream per head pod, named
``<cluster>.<namespace>.<pod>``, into this installation's workload group; each event's message is a JSON object
with the opaque line and the trusted identity the collector took from Kubernetes (cluster, installation,
namespace, pod and its UID, container, controlling Job and its UID). The query is scoped by the stream prefix of
the recorded Job's pods and a filter on the recorded Job UID. This source only fetches and converts: each page is
requested when the shared reader has consumed the previous one, each event becomes its line and that identity
(the pod only when the event's stream is that pod's), and the shared reader decides whether every event proves
the recorded launch. Events are passed on in the order CloudWatch returns them; one earlier than the event before
it makes the read incomplete, never reordered. A run without a recorded Job UID is not read here (it keeps its
saved copy and pod details).
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from datetime import datetime
from typing import Any

from app.adapters.compute.retained_logs import (
    PAGE_END,
    ReadBudget,
    RecordedLaunch,
    RetainedEntry,
    RetainedLogFailure,
    RetainedLogScope,
    RetainedLogSource,
    RetainedLogUnavailable,
    _PageEnd,
)


def _configured(value: Any) -> str:
    text = value.strip() if isinstance(value, str) else ""
    return "" if text == "null" else text


class EksRetainedLogs(RetainedLogSource):
    # Everything the collector records with a line: a missing field is as unusable as a different one.
    proves = frozenset({"cluster", "installation", "namespace", "container", "job", "job_uid", "pod", "pod_uid"})

    def scope(self, config: Mapping[str, Any], launch: RecordedLaunch, since: datetime) -> RetainedLogScope | None:
        from app.platform.aws_installation import installation_id, log_group_name

        account = _configured(config.get("aws_account_id"))
        region = _configured(config.get("aws_region"))
        cluster = _configured(config.get("gke_cluster_name"))
        installation = installation_id(account or None, region or None)
        if not launch.job_uid or not launch.consistent or not cluster or not installation:
            return None
        group = log_group_name(account, region, "workload")
        if not group:
            return None
        return RetainedLogScope(
            cluster,
            region,
            launch.namespace,
            launch.job_name,
            launch.job_uid,
            since,
            installation=installation,
            run_id=launch.run_id,
            launch_id=launch.launch_id,
            pod_uid=launch.pod_uid,
            destination=group,
        )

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
        self,
        config: Mapping[str, Any],
        scope: RetainedLogScope,
        page_size: int,
        context: Any = None,
        budget: ReadBudget | None = None,
    ) -> Iterator[RetainedEntry | _PageEnd]:
        from botocore import exceptions as boto

        provider, credentials = context
        assert scope.job_uid and scope.destination, "scope() never builds an EKS scope without a Job UID or group"
        group = scope.destination  # bound with the scope, before credentials (review round 2, finding 2)
        try:
            # A client that cannot be built (no region, a broken configuration) is unavailable here, so the run page
            # falls through to the saved copy (review round 2, finding 4). Cancellation is not an Exception.
            client = provider.client("logs", scope.location, session=credentials.session)
        except Exception as exc:
            raise RetainedLogUnavailable(RetainedLogFailure.UNAVAILABLE, type(exc).__name__) from None
        prefix = f"{scope.cluster}.{scope.namespace}.{scope.job_name}-"
        request = {
            "logGroupName": group,
            "logStreamNamePrefix": prefix,
            "startTime": int(scope.since.timestamp() * 1000),
            "filterPattern": '{ $.job_uid = "' + scope.job_uid + '" }',
            "limit": page_size,
        }
        seen: set[str] = set()
        token: str | None = None
        last = -1
        while True:
            if budget is not None:
                budget.remaining()  # every continuation within the shared budget (raises RetainedReadEnded)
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
                stamp = int(event.get("timestamp") or 0)
                if stamp < last:
                    raise RetainedLogUnavailable(RetainedLogFailure.INCOMPLETE)
                last = stamp
                yield self._entry(event, scope, prefix)
            yield PAGE_END
            token = page.get("nextToken")
            if not token:
                return
            # Continuation is followed through short and empty pages; a token seen before would loop.
            if token in seen:
                raise RetainedLogUnavailable(RetainedLogFailure.INCOMPLETE)
            seen.add(token)

    @staticmethod
    def _entry(event: Mapping[str, Any], scope: RetainedLogScope, prefix: str) -> RetainedEntry:
        """The event's line and the identity the collector recorded with it (the pod only when the stream is its)."""
        try:
            record = json.loads(event.get("message") or "")
        except ValueError:
            raise RetainedLogUnavailable(RetainedLogFailure.AMBIGUOUS) from None
        if not isinstance(record, dict) or not isinstance(record.get("log"), str):
            raise RetainedLogUnavailable(RetainedLogFailure.AMBIGUOUS)
        stream = str(event.get("logStreamName") or "")
        pod = record.get("pod")
        own_stream = (
            isinstance(pod, str) and stream.startswith(prefix) and stream == f"{scope.cluster}.{scope.namespace}.{pod}"
        )

        def text(key: str) -> str | None:
            value = record.get(key)
            return value if isinstance(value, str) else None

        evidence = {
            key: text(key) for key in ("cluster", "installation", "namespace", "container", "job", "job_uid", "pod_uid")
        }
        evidence["pod"] = pod if own_stream else None
        return RetainedEntry(record["log"], evidence)
