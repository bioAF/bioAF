"""GCP Cloud Logging implementation of LogSinkProvider."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from app.adapters.models import LogSinkFailure, LogSinkUnavailable
from app.adapters.observability.base import LogSinkProvider, build_bounded, configured

try:
    import google.cloud.logging as cloud_logging
    from google.cloud.logging_v2.handlers.transports import SyncTransport
except ImportError:  # pragma: no cover
    cloud_logging = None  # type: ignore[assignment]
    SyncTransport = None  # type: ignore[assignment,misc]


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

    async def build_handler(self, config: Mapping[str, Any], *, debug: bool = False) -> logging.Handler:
        project = configured(config.get("gcp_project_id"))
        if not project:
            raise LogSinkUnavailable(LogSinkFailure.CONFIGURATION)
        if cloud_logging is None:
            raise LogSinkUnavailable(LogSinkFailure.CLIENT)
        settings = {key: value for key, value in config.items() if value is not None}

        def build() -> logging.Handler:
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
                handler = client.get_default_handler(transport=SyncTransport)
            except Exception as exc:
                raise LogSinkUnavailable(LogSinkFailure.CLIENT, type(exc).__name__) from None
            handler.setLevel(logging.DEBUG if debug else logging.INFO)
            return handler

        return await build_bounded(build)
