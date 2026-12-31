"""AWS CloudWatch Logs implementation of LogSinkProvider (plan step 12).

The backend's direct records go to this installation's application log group, ``/bioaf/<installation>/application``
(``app.platform.aws_installation.log_group_name``), in the stream ``direct.backend``, as the app's instance-profile
identity (the credential BAL's refreshable session). The installer creates and owns the group; the app may only
create streams in it and put events. The handler is synchronous and is only ever called by the direct sink's one
sending thread (``logging_config``): it serializes each sanitized record with the same ``JsonFormatter`` stdout
uses, sends one ``PutLogEvents`` request with the SDK's bounded timeouts and retries, and returns a
``DeliveryResult``: kept, rejected (HTTP success with ``rejectedLogEventsInfo``) or the send failure's category. No
batching, spool or replay.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from typing import Any

from app.adapters.models import DeliveryResult, LogSinkFailure, LogSinkUnavailable
from app.adapters.observability.base import (
    DirectLogHandler,
    LogSinkProvider,
    build_bounded,
    configured,
)

DIRECT_STREAM = "direct.backend"


class CloudWatchLogsHandler(DirectLogHandler):
    """One sanitized record per PutLogEvents request, into a stream created idempotently on first use."""

    def __init__(self, client: Any, group: str, stream: str = DIRECT_STREAM) -> None:
        super().__init__()
        from app.logging_config import JsonFormatter

        self.client = client
        self.group = group
        self.stream = stream
        self.setFormatter(JsonFormatter())
        self.stream_ready = False

    def _ensure_stream(self) -> None:
        if self.stream_ready:
            return
        try:
            self.client.create_log_stream(logGroupName=self.group, logStreamName=self.stream)
        except self.client.exceptions.ResourceAlreadyExistsException:
            pass
        self.stream_ready = True

    def _put(self, event: dict) -> dict:
        self._ensure_stream()
        try:
            return self.client.put_log_events(logGroupName=self.group, logStreamName=self.stream, logEvents=[event])
        except self.client.exceptions.ResourceNotFoundException:
            # The stream was removed (the group never is): create it again, once, and resend.
            self.stream_ready = False
            self._ensure_stream()
            return self.client.put_log_events(logGroupName=self.group, logStreamName=self.stream, logEvents=[event])

    def deliver(self, record: logging.LogRecord) -> DeliveryResult:
        try:
            event = {"timestamp": int(getattr(record, "created", time.time()) * 1000), "message": self.format(record)}
            reply = self._put(event)
        except Exception as exc:
            return DeliveryResult(accepted=False, failure=_category(exc))
        if reply.get("rejectedLogEventsInfo"):
            # Too old, too new or expired: CloudWatch kept nothing of this one-event request.
            return DeliveryResult(accepted=False, failure="rejected")
        return DeliveryResult(accepted=True)


def _category(exc: BaseException) -> str:
    from botocore import exceptions as boto

    if isinstance(exc, boto.ClientError):
        code = str(exc.response.get("Error", {}).get("Code") or "")
        if code in ("AccessDeniedException", "UnrecognizedClientException", "ExpiredTokenException"):
            return "denied"
        if code in ("ThrottlingException", "ServiceUnavailableException"):
            return "throttled"
        if code in ("ResourceNotFoundException",):
            return "missing_group"
        return "rejected_request"
    if isinstance(exc, (boto.ConnectTimeoutError, boto.ReadTimeoutError)):
        return "timeout"
    if isinstance(exc, (boto.EndpointConnectionError, boto.ConnectionError, boto.HTTPClientError)):
        return "unreachable"
    if isinstance(exc, (boto.NoCredentialsError, boto.CredentialRetrievalError)):
        return "credentials"
    return "send_failed"


class AwsLogSinkProvider(LogSinkProvider):
    """Ships to this installation's CloudWatch Logs application group as the instance-profile identity."""

    backend = "aws"
    config_keys = ("aws_account_id", "aws_region")

    async def build_handler(self, config: Mapping[str, Any], *, debug: bool = False) -> DirectLogHandler:
        from app.adapters.credentials.aws import AwsCredentialsProvider
        from app.adapters.credentials.base import CredentialAcquisitionError
        from app.platform.aws_installation import log_group_name

        account = configured(config.get("aws_account_id"))
        region = configured(config.get("aws_region"))
        group = log_group_name(account, region, "application")
        if not group:
            raise LogSinkUnavailable(LogSinkFailure.CONFIGURATION)
        credentials = AwsCredentialsProvider()

        async def acquire():
            try:
                # Single-flight in the credential BAL; bounded here by the build's one deadline as well
                # (review round 2, finding 9). The refreshable session, never a key snapshot.
                return await credentials.acquire({"aws_region": region})
            except CredentialAcquisitionError as exc:
                raise LogSinkUnavailable(LogSinkFailure.CREDENTIALS, exc.exception_type) from None

        def build(context) -> CloudWatchLogsHandler:
            try:
                client = credentials.client("logs", region, session=context.session)
            except Exception as exc:
                raise LogSinkUnavailable(LogSinkFailure.CLIENT, type(exc).__name__) from None
            handler = CloudWatchLogsHandler(client, group)
            handler.setLevel(logging.DEBUG if debug else logging.INFO)
            return handler

        return await build_bounded(build, prepare=acquire)
