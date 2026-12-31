"""GCP Cloud Logging implementation of LogSinkProvider."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from app.adapters.models import DeliveryResult, LogSinkFailure, LogSinkUnavailable
from app.adapters.observability.base import DirectLogHandler, LogSinkProvider, build_bounded, configured, silence

try:
    import google.cloud.logging as cloud_logging
    from google.cloud.logging_v2.handlers.transports import SyncTransport
except ImportError:  # pragma: no cover
    cloud_logging = None  # type: ignore[assignment]
    SyncTransport = None  # type: ignore[assignment,misc]


def _category(exc: BaseException) -> str:
    """A send failure's category (never its text): the API refused the entry, or it was not reached."""
    try:
        from google.api_core import exceptions as gexc
    except ImportError:  # pragma: no cover
        return "send_failed"
    if isinstance(exc, (gexc.InvalidArgument, gexc.BadRequest, gexc.FailedPrecondition)):
        return "rejected"
    if isinstance(exc, (gexc.PermissionDenied, gexc.Unauthenticated, gexc.Forbidden)):
        return "credentials"
    if isinstance(exc, (ConnectionError, TimeoutError, gexc.ServiceUnavailable, gexc.DeadlineExceeded)):
        return "unreachable"
    return "send_failed"


class CloudLoggingDelivery(DirectLogHandler):
    """The Google SDK's synchronous handler under the one delivery contract (review round 2, finding 9).

    ``deliver`` runs the SDK handler (its own filter derives the resource, labels and HTTP request, then its
    synchronous transport sends) and returns what happened as a ``DeliveryResult``: a raised send failure, or one the
    SDK handler reports through its ``handleError``, is that delivery's failure and nothing else's. Closing closes the
    SDK handler once.
    """

    def __init__(self, sdk: logging.Handler) -> None:
        super().__init__(level=sdk.level)
        self.sdk = sdk
        self._sdk_close = sdk.close  # the SDK handler's own close, kept for this adapter's one close
        self._reported: BaseException | None = None
        self._closed = False
        sdk.handleError = self._handle_error  # type: ignore[method-assign]

    def release_from_shutdown(self) -> None:
        # The SDK handler is registered with logging on its own: its lock may be held by a send still blocked in
        # its transport, so logging.shutdown must not reach it either (review round 2, open item for finding 9).
        silence(self.sdk)
        silence(self)

    def _handle_error(self, record: logging.LogRecord) -> None:
        import sys

        self._reported = sys.exc_info()[1] or RuntimeError("handler error")

    def setLevel(self, level) -> None:  # noqa: N802 (logging's name)
        super().setLevel(level)
        self.sdk.setLevel(level)

    def deliver(self, record: logging.LogRecord) -> DeliveryResult:
        self._reported = None
        try:
            self.sdk.handle(record)
        except Exception as exc:
            return DeliveryResult(accepted=False, failure=_category(exc))
        if self._reported is not None:
            return DeliveryResult(accepted=False, failure=_category(self._reported))
        return DeliveryResult(accepted=True)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._sdk_close()
        finally:
            logging.Handler.close(self)


class GcpLogSinkProvider(LogSinkProvider):
    """Ships to Cloud Logging in the recorded project, as the app's configured Google identity."""

    backend = "gcp"
    config_keys = (
        "gcp_project_id",
        "gcp_credential_source",
        "gcp_service_account_key",
        "gcp_service_account_email",
        "gcp_bootstrap_sa_email",
    )

    async def build_handler(self, config: Mapping[str, Any], *, debug: bool = False) -> DirectLogHandler:
        project = configured(config.get("gcp_project_id"))
        if not project:
            raise LogSinkUnavailable(LogSinkFailure.CONFIGURATION)
        if cloud_logging is None:
            raise LogSinkUnavailable(LogSinkFailure.CLIENT)
        settings = {key: value for key, value in config.items() if value is not None}

        def build(_prepared: Any = None) -> DirectLogHandler:
            from app.adapters.credentials import create_credentials_provider

            # The configured identity (a key, impersonation, or the VM's Application Default Credentials). A failed
            # load is a failure: never retried as another identity.
            try:
                credentials = create_credentials_provider("gcp").load_credentials(settings)
            except Exception as exc:
                raise LogSinkUnavailable(LogSinkFailure.CREDENTIALS, type(exc).__name__) from None
            try:
                client = cloud_logging.Client(project=project, credentials=credentials)
                # Synchronous: the direct sink's one sending thread calls it (logging_config bounds the buffer),
                # so no background transport keeps its own unbounded queue.
                sdk = client.get_default_handler(transport=SyncTransport)
            except Exception as exc:
                raise LogSinkUnavailable(LogSinkFailure.CLIENT, type(exc).__name__) from None
            handler = CloudLoggingDelivery(sdk)
            handler.setLevel(logging.DEBUG if debug else logging.INFO)
            return handler

        return await build_bounded(build)
